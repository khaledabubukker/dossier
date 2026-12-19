"""The incident triage graph.

    receive -> triage -> retrieve -> diagnose -> [analyse] -> propose -> HUMAN

The graph interrupts before the human approval node. State is checkpointed at
every step, so a run can be paused for hours and resumed by thread id. The
graph never contains an "apply" node: `domain.autonomy` is validated at config
load time and fully autonomous remediation is deliberately unimplemented.
"""
from __future__ import annotations

import contextlib
import json
import sqlite3
import time
from typing import Any

from langgraph.checkpoint.sqlite import SqliteSaver
from langgraph.graph import END, START, StateGraph

from ..config import Settings
from ..config import settings as default_settings
from ..guardrails.core import GuardrailEngine
from ..models.router import ModelRouter, ModelUnavailable
from ..obs.trace import emit
from ..rag.pipeline import RagPipeline
from ..sandbox.runner import SandboxRunner
from . import prompts
from .state import IncidentState, Phase


def _event(name: str, **fields: Any) -> dict[str, Any]:
    return {"ts": time.time(), "step": name, **fields}


class IncidentAgent:
    def __init__(
        self,
        settings: Settings | None = None,
        *,
        router: ModelRouter | None = None,
        rag: RagPipeline | None = None,
        sandbox: SandboxRunner | None = None,
        guardrails: GuardrailEngine | None = None,
    ) -> None:
        self.s = settings or default_settings()
        self.router = router or ModelRouter(self.s)
        self.rag = rag or RagPipeline.build(self.s)
        self.sandbox = sandbox or SandboxRunner(self.s)
        self.guardrails = guardrails or GuardrailEngine(self.s)
        self._system = prompts.SYSTEM.format(role=str(self.s.get("domain.role", "an analyst")).strip())
        self._conn = self._open_checkpoint_db()
        self.checkpointer = SqliteSaver(self._conn)
        self.graph = self._build()

    # ------------------------------------------------------------ plumbing
    def _open_checkpoint_db(self) -> sqlite3.Connection:
        path = self.s.writable_path("checkpoints.sqlite_path", "./data/checkpoints.db")
        path.parent.mkdir(parents=True, exist_ok=True)
        conn = sqlite3.connect(path, check_same_thread=False, timeout=30.0)
        conn.execute("PRAGMA journal_mode=WAL")
        conn.execute("PRAGMA busy_timeout=30000")
        return conn

    def _build(self):
        g = StateGraph(IncidentState)
        g.add_node("receive", self.node_receive)
        g.add_node("triage", self.node_triage)
        g.add_node("retrieve", self.node_retrieve)
        g.add_node("diagnose", self.node_diagnose)
        g.add_node("analyse", self.node_analyse)
        g.add_node("propose", self.node_propose)
        g.add_node("await_approval", self.node_await_approval)

        g.add_edge(START, "receive")
        # Every hop checks for failure first. Without this a dead model still
        # walked the whole graph and halted at await_approval with an empty
        # proposal, which is indistinguishable from a successful run.
        g.add_conditional_edges("receive", self.route_after_receive,
                                {"triage": "triage", "stop": END})
        g.add_conditional_edges("triage", self._stop_if_failed("retrieve"),
                                {"retrieve": "retrieve", "stop": END})
        g.add_edge("retrieve", "diagnose")
        g.add_conditional_edges("diagnose", self.route_after_diagnose,
                                {"analyse": "analyse", "propose": "propose", "stop": END})
        g.add_edge("analyse", "propose")
        g.add_conditional_edges("propose", self._stop_if_failed("await_approval"),
                                {"await_approval": "await_approval", "stop": END})
        g.add_edge("await_approval", END)

        # Interrupt BEFORE the approval node: the run halts and waits for a human.
        return g.compile(checkpointer=self.checkpointer, interrupt_before=["await_approval"])

    # --------------------------------------------------------------- nodes
    def node_receive(self, state: IncidentState) -> dict[str, Any]:
        text = f"{state.get('title','')}\n{state.get('description','')}"
        result = self.guardrails.check_input(text, client_key=state.get("client_key", "anonymous"))
        emit(self.s, "guardrail_input", incident=state.get("incident_id"),
             allowed=result.allowed, findings=[f.rule for f in result.findings])
        if not result.allowed:
            return {
                "phase": Phase.BLOCKED.value,
                "guardrail_findings": result.to_dict()["findings"],
                "error": "Request blocked by guardrails: " + ", ".join(result.blocked_by),
                "events": [_event("receive", blocked=True)],
            }
        # Carry the sanitised text forward; the original is never used again.
        title, _, description = result.text.partition("\n")
        return {
            "phase": Phase.RECEIVED.value,
            "title": title or state.get("title", ""),
            "description": description or state.get("description", ""),
            "guardrail_findings": result.to_dict()["findings"],
            "events": [_event("receive", blocked=False)],
        }

    def route_after_receive(self, state: IncidentState) -> str:
        return "stop" if state.get("phase") == Phase.BLOCKED.value else "triage"

    @staticmethod
    def _stop_if_failed(next_node: str):
        """Short-circuit to END once a node has recorded a failure.

        A failed run must not reach await_approval: halting there sets
        `_awaiting_human`, which says a proposal is ready for review when none
        was produced.
        """
        def route(state: IncidentState) -> str:
            return "stop" if state.get("phase") == Phase.FAILED.value else next_node
        return route

    def node_triage(self, state: IncidentState) -> dict[str, Any]:
        prompt = prompts.TRIAGE.format(
            title=state.get("title", ""),
            description=state.get("description", ""),
            signals=json.dumps(state.get("signals", {}))[:2000],
        )
        degraded = None
        try:
            data = self.router.complete_json(prompt, task="triage", system=self._system)
        except ModelUnavailable as exc:
            # No provider at all: nothing downstream can work either.
            return {"phase": Phase.FAILED.value, "error": f"No model available: {exc}",
                    "events": [_event("triage", ok=False)]}
        except ValueError as exc:
            # Unusable JSON. Retrieval works from the title and description
            # alone, so a safe default beats ending the investigation — but the
            # degradation is recorded, not hidden.
            data = {}
            degraded = f"triage could not be parsed, defaults used: {exc}"
        triage = {
            # SEV2 when unknown: assuming the least severe case for an incident
            # nobody has classified is the wrong direction to be wrong in.
            "severity": str(data.get("severity") or ("SEV2" if degraded else "SEV3")).upper(),
            "component": str(data.get("component", "unknown")).lower(),
            "summary": str(data.get("summary", ""))[:500],
            "needs_code_analysis": bool(data.get("needs_code_analysis", False)),
        }
        out: dict[str, Any] = {
            "phase": Phase.TRIAGED.value, "triage": triage,
            "events": [_event("triage", degraded=bool(degraded),
                              **{k: triage[k] for k in ("severity", "component")})],
        }
        if degraded:
            out["guardrail_findings"] = [{"rule": "model_output", "action": "flag",
                                          "detail": degraded, "matched": []}]
        return out

    def node_retrieve(self, state: IncidentState) -> dict[str, Any]:
        triage = state.get("triage", {})
        query = " ".join(filter(None, [
            state.get("title", ""), state.get("description", "")[:600],
            triage.get("component", ""), triage.get("summary", ""),
        ]))
        hits = self.rag.retrieve(query)
        return {
            "phase": Phase.RETRIEVED.value,
            "context": self.rag.format_context(hits),
            "citations": sorted(self.rag.source_keys(hits)),
            "events": [_event("retrieve", documents=len(hits),
                              sources=sorted(self.rag.source_keys(hits)))],
        }

    def node_diagnose(self, state: IncidentState) -> dict[str, Any]:
        triage = state.get("triage", {})
        prompt = prompts.DIAGNOSE.format(
            title=state.get("title", ""),
            severity=triage.get("severity", "SEV3"),
            component=triage.get("component", "unknown"),
            description=state.get("description", ""),
            context=state.get("context", ""),
        )
        try:
            data = self.router.complete_json(prompt, task="diagnose", system=self._system)
        except ModelUnavailable as exc:
            return {"phase": Phase.FAILED.value, "error": f"No model available: {exc}",
                    "events": [_event("diagnose", ok=False)]}
        except ValueError as exc:
            # The retrieved documents are still worth putting in front of a
            # human even with no hypotheses attached.
            return {
                "phase": Phase.DIAGNOSED.value, "hypotheses": [],
                "guardrail_findings": [{"rule": "model_output", "action": "flag",
                                        "detail": f"diagnosis could not be parsed: {exc}",
                                        "matched": []}],
                "events": [_event("diagnose", hypotheses=0, degraded=True)],
            }
        hypotheses = data.get("hypotheses", []) or []
        return {"phase": Phase.DIAGNOSED.value, "hypotheses": hypotheses,
                "events": [_event("diagnose", hypotheses=len(hypotheses))]}

    def route_after_diagnose(self, state: IncidentState) -> str:
        if state.get("phase") == Phase.FAILED.value:
            return "stop"
        numeric = _numeric_series(state.get("signals", {}))
        # If a numeric series was supplied, compute over it regardless of what
        # triage thought: measured evidence always beats an eyeballed estimate.
        # The model can also ask for analysis it has data for.
        wants = bool(state.get("triage", {}).get("needs_code_analysis"))
        if not numeric:
            return "propose"
        if not (wants or len(numeric) >= 3):
            return "propose"
        return "analyse" if self.sandbox.available() else "propose"

    def node_analyse(self, state: IncidentState) -> dict[str, Any]:
        series = _numeric_series(state.get("signals", {}))
        leading = (state.get("hypotheses") or [{}])[0]
        prompt = prompts.CODEGEN.format(
            title=state.get("title", ""),
            hypothesis=json.dumps(leading)[:800],
            data_preview=json.dumps(series[:20]),
            allowed_imports=", ".join(sorted(self.s.get("sandbox.allowed_imports", []) or [])),
        )
        try:
            code = self.router.complete(prompt, task="codegen", system=self._system).text
        except ModelUnavailable as exc:
            return {"phase": Phase.ANALYSED.value,
                    "analysis": {"ran": False, "reason": f"No model available: {exc}"},
                    "events": [_event("analyse", ran=False)]}

        result = self.sandbox.run(code, data=series)
        analysis: dict[str, Any] = {
            "ran": result.ok,
            "stdout": result.stdout.strip()[:2000],
            "stderr": result.stderr.strip()[:1000],
            "duration_ms": result.duration_ms,
            "rejected_reason": result.rejected_reason,
            "violations": result.violations,
        }
        if result.ok and result.stdout.strip():
            try:
                analysis["parsed"] = json.loads(result.stdout.strip().splitlines()[-1])
            except json.JSONDecodeError:
                analysis["parsed"] = None
        return {"phase": Phase.ANALYSED.value, "analysis": analysis,
                "events": [_event("analyse", ran=result.ok, ms=result.duration_ms,
                                  violations=result.violations)]}

    def node_propose(self, state: IncidentState) -> dict[str, Any]:
        triage = state.get("triage", {})
        prompt = prompts.PROPOSE.format(
            title=state.get("title", ""),
            severity=triage.get("severity", "SEV3"),
            component=triage.get("component", "unknown"),
            hypotheses=json.dumps(state.get("hypotheses", []))[:2000],
            analysis=json.dumps(state.get("analysis", {}).get("parsed"))[:1000],
            context=state.get("context", ""),
        )
        try:
            data = self.router.complete_json(prompt, task="propose", system=self._system)
        except ModelUnavailable as exc:
            return {"phase": Phase.FAILED.value, "error": f"No model available: {exc}",
                    "events": [_event("propose", ok=False)]}
        except ValueError as exc:
            # A proposal cannot be invented, so this is a real failure. The
            # retrieval and any computed evidence are still on the thread.
            return {
                "phase": Phase.FAILED.value,
                "error": (f"The model did not return a usable proposal: {exc}. "
                          "The retrieved sources and computed evidence are still "
                          "attached to this incident."),
                "events": [_event("propose", ok=False)],
            }

        rendered = json.dumps(data)
        checked = self.guardrails.check_output(
            rendered,
            known_sources=set(state.get("citations", []) or []),
            client_key=state.get("client_key", "anonymous"),
        )
        with contextlib.suppress(json.JSONDecodeError):
            data = json.loads(checked.text)

        proposal = {
            "proposed_fix": str(data.get("proposed_fix", ""))[:2000],
            "rationale": str(data.get("rationale", ""))[:2000],
            "risk": str(data.get("risk", "unknown")).lower(),
            "rollback": str(data.get("rollback", ""))[:1000],
            # Config-enforced, not model-decided. The model cannot opt out.
            "requires_human_approval": True,
            "autonomy": str(self.s.get("domain.autonomy", "propose_only")),
        }
        return {
            "phase": Phase.AWAITING_APPROVAL.value,
            "proposal": proposal,
            "guardrail_findings": checked.to_dict()["findings"],
            "events": [_event("propose", risk=proposal["risk"],
                              flags=[f.rule for f in checked.findings])],
        }

    def node_await_approval(self, state: IncidentState) -> dict[str, Any]:
        """Runs only after a human resumes the thread with a decision."""
        approval = state.get("approval") or {}
        decision = str(approval.get("decision", "")).lower()
        phase = Phase.APPROVED.value if decision == "approve" else Phase.REJECTED.value
        return {"phase": phase,
                "events": [_event("approval", decision=decision or "none",
                                  approver=approval.get("approver"))]}

    # --------------------------------------------------------------- public
    def start(self, incident: dict[str, Any], thread_id: str) -> dict[str, Any]:
        config = {"configurable": {"thread_id": thread_id}}
        self.graph.invoke(incident, config)
        return self.snapshot(thread_id)

    def resume(self, thread_id: str, approval: dict[str, Any]) -> dict[str, Any]:
        config = {"configurable": {"thread_id": thread_id}}
        self.graph.update_state(config, {"approval": approval})
        self.graph.invoke(None, config)
        return self.snapshot(thread_id)

    def snapshot(self, thread_id: str) -> dict[str, Any]:
        config = {"configurable": {"thread_id": thread_id}}
        snap = self.graph.get_state(config)
        values = dict(snap.values) if snap and snap.values else {}
        values["_next"] = list(snap.next) if snap else []
        values["_awaiting_human"] = bool(snap and snap.next and "await_approval" in snap.next)
        return values


def _numeric_series(signals: dict[str, Any]) -> list[float]:
    """Pull the first numeric list out of the signals payload."""
    for value in (signals or {}).values():
        if isinstance(value, list) and value and all(isinstance(v, (int, float)) for v in value):
            return [float(v) for v in value]
    return []
