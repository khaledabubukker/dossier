"""FastAPI service.

Scope note for anyone reading the code: there is no endpoint that applies a
change to any system. The agent proposes; a human approves; applying the change
remains a human action outside this service. That is enforced by the absence of
the capability, not by a flag.
"""
from __future__ import annotations

import logging
import uuid
from contextlib import asynccontextmanager
from typing import Any

from fastapi import Depends, FastAPI, HTTPException, Request
from fastapi.responses import FileResponse, JSONResponse, PlainTextResponse
from fastapi.staticfiles import StaticFiles

from ..agent.graph import IncidentAgent
from ..agent.postmortem import render_postmortem
from ..config import REPO_ROOT, settings
from ..obs.trace import usage_summary
from ..store.incidents import IncidentIndex, IncidentRecord
from .auth import auth_mode, require_api_key
from .runner import IncidentRunner
from .schemas import (
    ApprovalRequest,
    IncidentList,
    IncidentRequest,
    IncidentResponse,
    IncidentSummary,
    WebhookResponse,
)
from .webhooks import alerts_to_incidents

log = logging.getLogger("dossier")

_state: dict[str, Any] = {}


@asynccontextmanager
async def lifespan(app: FastAPI):
    s = settings()
    logging.basicConfig(level=str(s.get("app.log_level", "INFO")))
    agent = IncidentAgent(s)
    # Ingest the corpus on boot if the store is empty, so a fresh demo works.
    try:
        if agent.rag.store.count() == 0:
            n = agent.rag.ingest_dir()
            log.info("ingested %s chunks into the knowledge store", n)
    except Exception:  # noqa: BLE001 - never block startup on ingest
        log.exception("corpus ingest failed; retrieval will return nothing")
    if auth_mode() == "open" and s.env != "demo":
        log.warning("DOSSIER_API_KEY is not set: state-changing endpoints are open")
    index = IncidentIndex(s.writable_path("incidents.sqlite_path", "./data/incidents.db"))
    _state["agent"] = agent
    _state["settings"] = s
    _state["index"] = index
    _state["runner"] = IncidentRunner(agent, index,
                                      max_workers=int(s.get("app.max_concurrent_runs", 4)))
    yield
    runner = _state.get("runner")
    if runner:
        runner.shutdown()
    _state.clear()


def get_agent() -> IncidentAgent:
    agent = _state.get("agent")
    if agent is None:
        raise HTTPException(503, "Service is still starting")
    return agent


def get_index() -> IncidentIndex:
    index = _state.get("index")
    if index is None:
        raise HTTPException(503, "Service is still starting")
    return index


def get_runner() -> IncidentRunner:
    runner = _state.get("runner")
    if runner is None:
        raise HTTPException(503, "Service is still starting")
    return runner


s0 = settings()
app = FastAPI(
    title=str(s0.get("app.display_name", "AI Agent")),
    version="1.0.0",
    description=(
        "Incident triage agent. Investigates and proposes; never applies changes. "
        "Every proposal requires named human approval."
    ),
    lifespan=lifespan,
)


def _client_key(request: Request) -> str:
    return request.client.host if request.client else "anonymous"


@app.get("/health")
def health() -> dict[str, Any]:
    return {"status": "ok"}


@app.get("/ready")
def ready(agent: IncidentAgent = Depends(get_agent)) -> dict[str, Any]:
    return {
        "status": "ready",
        "documents": agent.rag.store.count(),
        # A reason, not a bare boolean: a silently dead sandbox is the worst
        # failure mode this service has.
        "sandbox": agent.sandbox.diagnose(),
        "autonomy": str(agent.s.get("domain.autonomy")),
        "auth": auth_mode(),
        "config": agent.s.path.name,
        "env_overrides": len(getattr(agent.s, "env_overrides", []) or []),
    }


@app.get("/usage")
def usage() -> dict[str, Any]:
    return usage_summary(settings())


@app.post("/incidents", response_model=IncidentResponse, status_code=202, dependencies=[Depends(require_api_key)])
def create_incident(
    body: IncidentRequest,
    request: Request,
    wait: bool = False,
    agent: IncidentAgent = Depends(get_agent),
    index: IncidentIndex = Depends(get_index),
    runner: IncidentRunner = Depends(get_runner),
) -> IncidentResponse:
    """Start an investigation.

    Returns 202 immediately and runs in the background: a real model chain takes
    minutes and would otherwise time out the request. Poll GET /incidents/{id};
    the phase advances as each node checkpoints. Pass ?wait=true to block, which
    is what the CLI and the tests use.
    """
    thread_id = f"inc-{uuid.uuid4().hex[:12]}"
    payload = {
        "incident_id": body.incident_id or thread_id,
        "title": body.title,
        "description": body.description,
        "signals": body.signals,
        "client_key": _client_key(request),
    }
    index.create(IncidentRecord(thread_id=thread_id, incident_id=payload["incident_id"],
                                title=body.title, phase="queued", source="api"))

    if wait:
        state = agent.start(payload, thread_id)
        index.update_from_state(thread_id, state)
        return _to_response(thread_id, state, running=False)

    runner.submit(payload, thread_id)
    return _to_response(thread_id, {"phase": "queued"}, running=True)


@app.get("/incidents", response_model=IncidentList)
def list_incidents(
    limit: int = 50,
    open_only: bool = False,
    index: IncidentIndex = Depends(get_index),
) -> IncidentList:
    records = index.list(limit=min(limit, 200), open_only=open_only)
    return IncidentList(
        incidents=[IncidentSummary(**r.to_dict()) for r in records],
        stats=index.stats(),
    )


@app.get("/incidents/{thread_id}", response_model=IncidentResponse)
def get_incident(
    thread_id: str,
    agent: IncidentAgent = Depends(get_agent),
    index: IncidentIndex = Depends(get_index),
    runner: IncidentRunner = Depends(get_runner),
) -> IncidentResponse:
    state = agent.snapshot(thread_id)
    running = runner.is_running(thread_id)
    if not state or "phase" not in state:
        record = index.get(thread_id)
        if record is None:
            raise HTTPException(404, "No such incident thread")
        # Queued but no checkpoint written yet.
        return _to_response(thread_id, {"phase": record.phase, "error": record.error},
                            running=running)
    return _to_response(thread_id, state, running=running)


@app.post("/incidents/{thread_id}/approval", response_model=IncidentResponse, dependencies=[Depends(require_api_key)])
def decide(
    thread_id: str,
    body: ApprovalRequest,
    agent: IncidentAgent = Depends(get_agent),
    index: IncidentIndex = Depends(get_index),
) -> IncidentResponse:
    """Record a human decision and resume the paused run.

    This records the decision. It does not apply the change to any system.
    """
    current = agent.snapshot(thread_id)
    if not current or "phase" not in current:
        raise HTTPException(404, "No such incident thread")
    if not current.get("_awaiting_human"):
        raise HTTPException(409, f"Thread is not awaiting approval (phase={current.get('phase')})")
    state = agent.resume(thread_id, body.model_dump())
    index.update_from_state(thread_id, state)
    return _to_response(thread_id, state)


@app.get("/incidents/{thread_id}/postmortem", response_class=PlainTextResponse)
def postmortem(
    thread_id: str,
    agent: IncidentAgent = Depends(get_agent),
    index: IncidentIndex = Depends(get_index),
) -> str:
    """Render the incident as a markdown post-mortem.

    Assembled from recorded state only; no model is called, so the document
    cannot contain a detail the run did not actually produce.
    """
    state = agent.snapshot(thread_id)
    if not state or "phase" not in state:
        raise HTTPException(404, "No such incident thread")
    return render_postmortem(state, record=index.get(thread_id))


@app.post("/incidents/{thread_id}/learn", dependencies=[Depends(require_api_key)])
def learn_from_incident(
    thread_id: str,
    agent: IncidentAgent = Depends(get_agent),
    index: IncidentIndex = Depends(get_index),
) -> dict[str, Any]:
    """Write the post-mortem into the corpus so future incidents can cite it.

    Only a resolved incident is admitted: an unreviewed proposal is not
    evidence, and feeding one back would let the agent cite its own guesses.
    """
    state = agent.snapshot(thread_id)
    if not state or "phase" not in state:
        raise HTTPException(404, "No such incident thread")
    if state.get("phase") not in {"approved", "rejected"}:
        raise HTTPException(
            409,
            "Only an incident a human has approved or rejected can enter the knowledge "
            f"base (phase={state.get('phase')}). An unreviewed proposal is not evidence.",
        )
    learned = agent.rag.learned_dir
    learned.mkdir(parents=True, exist_ok=True)
    slug = f"incident-{thread_id}"
    path = learned / f"{slug}.md"
    path.write_text(render_postmortem(state, record=index.get(thread_id)), encoding="utf-8")
    chunks = agent.rag.ingest_file(path)
    return {"ingested_chunks": chunks, "source_key": slug,
            "documents_in_store": agent.rag.store.count()}


@app.post("/webhooks/alert", response_model=WebhookResponse, status_code=202, dependencies=[Depends(require_api_key)])
def alert_webhook(
    payload: dict[str, Any],
    request: Request,
    index: IncidentIndex = Depends(get_index),
    runner: IncidentRunner = Depends(get_runner),
) -> WebhookResponse:
    """Ingest a Prometheus Alertmanager webhook and investigate each firing alert.

    The payload is untrusted data from an external system, so it passes through
    exactly the same guardrails as a typed request: an alert annotation carrying
    an instruction is blocked like any other injection attempt.
    """
    incidents = alerts_to_incidents(payload)
    total = len(payload.get("alerts") or [])
    thread_ids: list[str] = []
    for item in incidents:
        thread_id = f"alrt-{uuid.uuid4().hex[:12]}"
        index.create(IncidentRecord(thread_id=thread_id, incident_id=item["incident_id"],
                                    title=item["title"], phase="queued", source="webhook"))
        runner.submit({**item, "client_key": _client_key(request)}, thread_id)
        thread_ids.append(thread_id)
    return WebhookResponse(accepted=len(thread_ids),
                           ignored=total - len(thread_ids),
                           thread_ids=thread_ids)


@app.exception_handler(Exception)
async def unhandled(request: Request, exc: Exception) -> JSONResponse:  # pragma: no cover
    log.exception("unhandled error on %s", request.url.path)
    return JSONResponse(status_code=500, content={"detail": "Internal error"})


def _to_response(thread_id: str, state: dict[str, Any], *, running: bool = False) -> IncidentResponse:
    return IncidentResponse(
        thread_id=thread_id,
        phase=str(state.get("phase", "unknown")),
        awaiting_human=bool(state.get("_awaiting_human")),
        running=running,
        approval=state.get("approval"),
        triage=state.get("triage"),
        hypotheses=state.get("hypotheses", []) or [],
        analysis=state.get("analysis"),
        proposal=state.get("proposal"),
        citations=state.get("citations", []) or [],
        guardrail_findings=state.get("guardrail_findings", []) or [],
        events=state.get("events", []) or [],
        error=state.get("error"),
    )


# -- demo UI (served last so it never shadows an API route) -------------------
_WEB = REPO_ROOT / "web"
if _WEB.exists():
    app.mount("/static", StaticFiles(directory=_WEB), name="static")

    @app.get("/", include_in_schema=False)
    def index() -> FileResponse:
        return FileResponse(_WEB / "index.html")
