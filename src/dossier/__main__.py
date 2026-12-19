"""Command line interface.

    python -m dossier triage "title" --description "..." [--signals '[1,2,3]']
    python -m dossier list [--open]
    python -m dossier show <thread_id>
    python -m dossier approve <thread_id> --by <name> [--note "..."]
    python -m dossier reject  <thread_id> --by <name>
    python -m dossier postmortem <thread_id> [--learn]
    python -m dossier ingest
    python -m dossier doctor

Runs the agent in-process against the same config block as the service, so it
works in a terminal, a cron job or a CI step with no server running.
"""
from __future__ import annotations

import argparse
import json
import sys
import uuid
from pathlib import Path
from typing import Any

from .agent.graph import IncidentAgent
from .agent.postmortem import render_postmortem
from .config import load_settings
from .store.incidents import IncidentIndex, IncidentRecord

GREEN, YELLOW, RED, DIM, BOLD, OFF = (
    "\033[32m", "\033[33m", "\033[31m", "\033[2m", "\033[1m", "\033[0m"
)
PHASE_COLOUR = {
    "approved": GREEN, "rejected": RED, "blocked": RED, "failed": RED,
    "awaiting_approval": YELLOW, "queued": DIM,
}


def _colour(text: str, code: str) -> str:
    return text if not sys.stdout.isatty() else f"{code}{text}{OFF}"


def _build() -> tuple[IncidentAgent, IncidentIndex]:
    s = load_settings()
    agent = IncidentAgent(s)
    if agent.rag.store.count() == 0:
        agent.rag.ingest_dir()
    return agent, IncidentIndex(s.resolve_path("incidents.sqlite_path", "./data/incidents.db"))


def _print_state(thread_id: str, state: dict[str, Any]) -> None:
    phase = str(state.get("phase", "unknown"))
    print(f"\n  {_colour(BOLD + phase.upper(), PHASE_COLOUR.get(phase, ''))}   {DIM}{thread_id}{OFF}\n")
    if state.get("error"):
        print(f"  {_colour('error:', RED)} {state['error']}\n")
    triage = state.get("triage") or {}
    if triage:
        print(f"  triage     {triage.get('severity')}  {triage.get('component')}")
        print(f"             {triage.get('summary', '')}")
    if state.get("citations"):
        print(f"  sources    {', '.join(state['citations'])}")
    for i, h in enumerate(state.get("hypotheses") or [], 1):
        print(f"  cause {i}    {h.get('cause')}  ({h.get('confidence')})")
    analysis = state.get("analysis") or {}
    if analysis.get("ran"):
        print(f"  evidence   {json.dumps(analysis.get('parsed'))}  "
              f"{DIM}(sandboxed, {analysis.get('duration_ms')}ms){OFF}")
    elif analysis.get("rejected_reason"):
        print(f"  evidence   {DIM}not run: {analysis['rejected_reason']}{OFF}")
    proposal = state.get("proposal") or {}
    if proposal:
        print(f"\n  {BOLD}proposal{OFF}   {proposal.get('proposed_fix')}")
        print(f"  rationale  {proposal.get('rationale')}")
        print(f"  risk       {proposal.get('risk')}")
        print(f"  rollback   {proposal.get('rollback')}")
    for f in state.get("guardrail_findings") or []:
        print(f"  guardrail  {f.get('action')}: {f.get('rule')} — {f.get('detail')}")
    if state.get("_awaiting_human"):
        print(f"\n  {_colour('Waiting for a human decision.', YELLOW)} Approve with:")
        print(f"    python -m dossier approve {thread_id} --by \"$USER\"\n")
    else:
        print()


def cmd_triage(args: argparse.Namespace) -> int:
    agent, index = _build()
    thread_id = f"cli-{uuid.uuid4().hex[:12]}"
    signals: dict[str, Any] = {}
    if args.signals:
        parsed = json.loads(args.signals)
        signals = parsed if isinstance(parsed, dict) else {"series": parsed}
    description = args.description or (sys.stdin.read() if not sys.stdin.isatty() else "")
    if len(description.strip()) < 10:
        print("error: --description needs at least 10 characters (or pipe it on stdin)",
              file=sys.stderr)
        return 2
    index.create(IncidentRecord(thread_id=thread_id, incident_id=thread_id,
                                title=args.title, phase="queued", source="cli"))
    state = agent.start({"incident_id": thread_id, "title": args.title,
                         "description": description, "signals": signals,
                         "client_key": "cli"}, thread_id)
    index.update_from_state(thread_id, state)
    _print_state(thread_id, state)
    return 0 if state.get("phase") != "failed" else 1


def cmd_list(args: argparse.Namespace) -> int:
    _, index = _build()
    records = index.list(limit=args.limit, open_only=args.open)
    if not records:
        print("  no incidents recorded")
        return 0
    stats = index.stats()
    print(f"\n  {stats['total']} incidents, {stats['open']} open, "
          f"{stats['awaiting_approval']} awaiting approval\n")
    for r in records:
        phase = _colour(r.phase.ljust(18), PHASE_COLOUR.get(r.phase, ""))
        print(f"  {r.thread_id}  {phase} {str(r.severity or '-').ljust(5)} "
              f"{str(r.component or '-').ljust(14)} {r.title[:46]}")
    print()
    return 0


def cmd_show(args: argparse.Namespace) -> int:
    agent, _ = _build()
    state = agent.snapshot(args.thread_id)
    if not state or "phase" not in state:
        print(f"error: no such incident {args.thread_id}", file=sys.stderr)
        return 1
    _print_state(args.thread_id, state)
    return 0


def _decide(args: argparse.Namespace, decision: str) -> int:
    agent, index = _build()
    current = agent.snapshot(args.thread_id)
    if not current or "phase" not in current:
        print(f"error: no such incident {args.thread_id}", file=sys.stderr)
        return 1
    if not current.get("_awaiting_human"):
        print(f"error: not awaiting approval (phase={current.get('phase')})", file=sys.stderr)
        return 1
    state = agent.resume(args.thread_id, {"decision": decision, "approver": args.by,
                                          "note": args.note})
    index.update_from_state(args.thread_id, state)
    _print_state(args.thread_id, state)
    return 0


def cmd_postmortem(args: argparse.Namespace) -> int:
    agent, index = _build()
    state = agent.snapshot(args.thread_id)
    if not state or "phase" not in state:
        print(f"error: no such incident {args.thread_id}", file=sys.stderr)
        return 1
    doc = render_postmortem(state, record=index.get(args.thread_id))
    if args.learn:
        if state.get("phase") not in {"approved", "rejected"}:
            print("error: only a reviewed incident can enter the knowledge base "
                  f"(phase={state.get('phase')})", file=sys.stderr)
            return 1
        learned = agent.rag.learned_dir
        learned.mkdir(parents=True, exist_ok=True)
        path = learned / f"incident-{args.thread_id}.md"
        path.write_text(doc, encoding="utf-8")
        print(f"  wrote {path} and ingested {agent.rag.ingest_file(path)} chunks")
        return 0
    print(doc)
    return 0


def cmd_eval(args: argparse.Namespace) -> int:
    """Run the quality gate: offline, live, or across several models at once."""
    import os

    from .evaluate import evaluate_model

    models = [m.strip() for m in (args.models or "").split(",") if m.strip()]
    live = args.live or bool(models)

    if live:
        os.environ.pop("DOSSIER_STUB_LLM", None)
    else:
        os.environ["DOSSIER_STUB_LLM"] = "1"

    s = load_settings()
    dataset = s.resolve_path("evals.dataset", "./evals/datasets/incidents.jsonl")
    if not dataset.exists():
        print(f"error: dataset not found at {dataset}", file=sys.stderr)
        return 1
    thresholds = dict(s.get("evals.thresholds", {}) or {})

    def progress(done: int, total: int, case_id: str) -> None:
        if live and sys.stdout.isatty():
            print(f"\r  {done}/{total}  {case_id:<14}", end="", flush=True)

    if live:
        print(f"\n  Running the gate against a live provider. Expect minutes per model "
              f"on CPU.\n  {DIM}Offline stub runs take under a second; this does not.{OFF}")

    runs = []
    for model in models or [None]:
        label = model or ("live" if live else "stub")
        print(f"\n  {BOLD}{label}{OFF}")
        try:
            runs.append(evaluate_model(load_settings(), dataset, model=model,
                                       progress=progress))
        except Exception as exc:  # noqa: BLE001 - one bad model must not lose the rest
            print(f"\r  {_colour('failed', RED)}: {type(exc).__name__}: {exc}")
            if len(models) <= 1:
                return 1
            continue
        if live and sys.stdout.isatty():
            print("\r" + " " * 40, end="\r")

    if not runs:
        print("  no model completed the gate", file=sys.stderr)
        return 1

    if len(runs) > 1:
        return _report_comparison(runs, thresholds, s)
    return _report_single(runs[0], thresholds, live)


def _report_comparison(runs: list, thresholds: dict, s: Any) -> int:
    from .evaluate import comparison_table, verdict

    if True:
        table = comparison_table(runs, thresholds)
        print(f"\n{table}\n")
        out = s.resolve_path("evals.dataset", "./evals/datasets/incidents.jsonl")
        report = out.parents[1] / "results" / "comparison.md"
        report.parent.mkdir(parents=True, exist_ok=True)
        report.write_text(
            "# Model comparison\n\nSame 12 incidents, same gate, one run per model.\n\n"
            + table + "\n", encoding="utf-8")
        print(f"  {DIM}Markdown written to {report} — paste it into the README.{OFF}\n")
        valid = [r for r in runs if r.get("_valid", True)]
        if not valid:
            print(f"  {_colour('No model produced any result.', RED)} Check "
                  f"`dossier doctor --live` first — this is a provider problem, "
                  f"not a quality one.\n")
            return 1
        best = [r for r in valid if not verdict(r, thresholds)]
        if best:
            print(f"  Passes every gate: {', '.join(r['_model'] for r in best)}\n")
        else:
            closest = min(valid, key=lambda r: len(verdict(r, thresholds)))
            print(f"  {_colour('No model passed every gate.', YELLOW)} Closest: "
                  f"{closest['_model']} ({'; '.join(verdict(closest, thresholds))})\n")
        return 0
    return 0


def _report_single(run: dict, thresholds: dict, live: bool) -> int:
    from .evaluate import verdict

    print(f"\n  {'metric':<24} {'value':>8}  {'gate':>8}  result")
    print("  " + "-" * 54)
    for metric, gate in thresholds.items():
        value = run.get(metric)
        if value is None:
            continue
        ok = value <= gate if metric.endswith("_leak_rate") else value >= gate
        flag = _colour("PASS", GREEN) if ok else _colour("FAIL", RED)
        print(f"  {metric:<24} {value:>8.3f}  {gate:>8.3f}  {flag}")
    for metric in ("retrieval_hit_rate", "approval_gate_rate", "component_accuracy"):
        if metric not in thresholds and metric in run:
            print(f"  {metric:<24} {run[metric]:>8.3f}  {'-':>8}  (reported)")

    failures = verdict(run, thresholds)
    if failures:
        print(f"\n  {_colour('Gate failed', RED)}:\n   - " + "\n   - ".join(failures))
        if live:
            print(f"\n  {DIM}If citation_rate is the miss, that is usually the model, not "
                  f"the prompts. Try: dossier eval --models {run['_model']},qwen2.5:7b{OFF}")
        print()
        return 1
    print(f"\n  {_colour('Gate passed', GREEN)} in {run['_duration_s']}s.\n")
    return 0


def cmd_ingest(_: argparse.Namespace) -> int:
    agent, _idx = _build()
    print(f"  ingested {agent.rag.ingest_dir()} chunks; "
          f"{agent.rag.store.count()} documents in the store")
    return 0


def _probe_provider(settings: Any) -> int:
    """Make one real model call and report what came back.

    The offline stub proves the graph works; it proves nothing about whether
    Ollama is reachable or whether the model can produce parseable JSON. This
    is the check that answers "is my model actually wired up".
    """
    import os
    import time

    from .models.router import ModelRouter, ModelUnavailable

    os.environ.pop("DOSSIER_STUB_LLM", None)
    router = ModelRouter(settings)

    print(f"\n  provider order    {', '.join(router._provider_order('triage'))}")
    started = time.perf_counter()
    try:
        completion = router.complete("Reply with the single word: ready.",
                                     task="triage", max_tokens=16)
    except ModelUnavailable as exc:
        print(f"  live call         {_colour('failed', RED)}")
        for line in str(exc).split(" | "):
            print(f"                    {line}")
        print(f"\n  {DIM}Ollama: check `ollama serve` is running and `ollama pull "
              f"{settings.get('models.router.providers.local-ollama.model')}` has "
              f"finished.{OFF}\n")
        return 1
    elapsed = int((time.perf_counter() - started) * 1000)
    print(f"  live call         {_colour('ok', GREEN)} — {completion.provider}/"
          f"{completion.model}, {elapsed}ms, {completion.total_tokens} tokens")
    print(f"  reply             {completion.text.strip()[:60]!r}")

    # The real question for a small model is whether it can produce JSON.
    started = time.perf_counter()
    try:
        data = router.complete_json(
            'Classify this incident. Reply with JSON holding exactly the keys '
            '"severity" (SEV1, SEV2 or SEV3) and "component".\n\n'
            "Incident: database connection pool exhausted, requests timing out.",
            task="triage")
    except Exception as exc:  # noqa: BLE001 - any failure here is the answer
        print(f"  structured output {_colour('failed', RED)} — {type(exc).__name__}: {exc}")
        print(f"\n  {DIM}The model answers but will not produce JSON reliably. Try a "
              f"larger model (qwen2.5:7b or llama3.1:8b) before tuning prompts.{OFF}\n")
        return 1
    print(f"  structured output {_colour('ok', GREEN)} — "
          f"{int((time.perf_counter() - started) * 1000)}ms, parsed {sorted(data)[:4]}")
    print(f"\n  {DIM}Next: dossier eval --live, to see whether the quality gate still "
          f"passes with this model.{OFF}\n")
    return 0


def cmd_doctor(args: argparse.Namespace) -> int:
    """Report whether every moving part is actually working."""
    from .config import check_writable

    s = load_settings()
    print(f"\n  config            {s.path}")
    print(f"  env overrides     {len(getattr(s, 'env_overrides', []) or [])}")

    # Writability first: everything below needs it, and SQLite's own error for
    # an unwritable directory ("disk I/O error") sends people the wrong way.
    # Group by directory: three settings usually share one, and repeating the
    # same failure three times buries the one thing the reader needs.
    bad: dict[Path, tuple[str, list[str]]] = {}
    for key, default in [("rag.sqlite_path", "./data/vectors.db"),
                         ("checkpoints.sqlite_path", "./data/checkpoints.db"),
                         ("incidents.sqlite_path", "./data/incidents.db")]:
        directory = s.resolve_path(key, default).parent
        if directory in bad:
            bad[directory][1].append(key)
        elif problem := check_writable(directory):
            bad[directory] = (problem, [key])
    if bad:
        print(f"  state directory   {_colour('not usable', RED)}")
        for directory, (problem, keys) in bad.items():
            print(f"                    {directory}")
            print(f"                    {problem}")
            overrides = " ".join(f"DOSSIER__{k.upper().replace('.', '__')}=<path>" for k in keys)
            print(f"                    {DIM}override with: {overrides}{OFF}")
        print()
        return 1
    print(f"  state directory   {_colour('writable', GREEN)}")

    agent = IncidentAgent(s)
    sandbox = agent.sandbox.diagnose()
    print(f"  autonomy          {s.get('domain.autonomy')}")
    print(f"  documents         {agent.rag.store.count()}")
    print(f"  embeddings        {s.get('embeddings.provider')}")
    print(f"  vector store      {s.get('rag.store')}")
    if sandbox["available"]:
        detail = f" ({sandbox.get('image')}, engine {sandbox.get('daemon_version')})"
        print(f"  sandbox           {_colour('ready', GREEN)}{detail}")
    else:
        print(f"  sandbox           {_colour('unavailable', RED)} — {sandbox['reason']}")
    if sandbox.get("note"):
        print(f"                    {DIM}{sandbox['note']}{OFF}")
    # The config promises the agent a set of imports; the image has to deliver
    # them. Otherwise the static check passes and the container fails at runtime
    # with ModuleNotFoundError, which looks like a bug in the agent.
    if sandbox["available"] and sandbox.get("image_present"):
        allowed = sorted(s.get("sandbox.allowed_imports", []) or [])
        probe = "\n".join(f"import {m}" for m in allowed) + "\nprint('ok')"
        result = agent.sandbox.run(probe)
        if result.ok:
            print(f"  sandbox imports   {_colour('all available', GREEN)} "
                  f"({len(allowed)} allowed)")
        else:
            missing = [ln.split("'")[1] for ln in (result.stderr or "").splitlines()
                       if "ModuleNotFoundError" in ln and "'" in ln]
            print(f"  sandbox imports   {_colour('missing from the image', RED)}"
                  f"{': ' + ', '.join(missing) if missing else ''}")
            print(f"                    {DIM}sandbox.allowed_imports promises modules "
                  f"{s.get('sandbox.image')} does not have. Build "
                  f"deploy/sandbox/Dockerfile, or trim the list.{OFF}")

    providers = list((s.get("models.router.providers") or {}).keys())
    print(f"  model providers   {', '.join(providers)}")
    missing = [p for p in providers
               if (env := s.get(f"models.router.providers.{p}.api_key_env")) and not s.secret(env)]
    if missing:
        print(f"                    {DIM}no key set for: {', '.join(missing)}{OFF}")

    if getattr(args, "live", False):
        return _probe_provider(s)

    print(f"\n  {DIM}Add --live to make a real model call and check the provider.{OFF}\n")
    return 0 if sandbox["available"] else 1


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(prog="dossier", description=__doc__,
                                formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = p.add_subparsers(dest="command", required=True)

    t = sub.add_parser("triage", help="investigate an incident")
    t.add_argument("title")
    t.add_argument("--description", "-d", default=None, help="or pipe it on stdin")
    t.add_argument("--signals", "-s", default=None, help="JSON list or object of numeric signals")
    t.set_defaults(fn=cmd_triage)

    ls = sub.add_parser("list", help="list recorded incidents")
    ls.add_argument("--limit", type=int, default=25)
    ls.add_argument("--open", action="store_true", help="only unresolved incidents")
    ls.set_defaults(fn=cmd_list)

    sh = sub.add_parser("show", help="show one incident")
    sh.add_argument("thread_id")
    sh.set_defaults(fn=cmd_show)

    for name, decision in (("approve", "approve"), ("reject", "reject")):
        d = sub.add_parser(name, help=f"{name} a pending proposal")
        d.add_argument("thread_id")
        d.add_argument("--by", required=True, help="your name; approvals are attributed")
        d.add_argument("--note", default="")
        d.set_defaults(fn=lambda a, _d=decision: _decide(a, _d))

    pm = sub.add_parser("postmortem", help="render the post-mortem")
    pm.add_argument("thread_id")
    pm.add_argument("--learn", action="store_true",
                    help="write it into the corpus so future incidents can cite it")
    pm.set_defaults(fn=cmd_postmortem)

    sub.add_parser("ingest", help="load the knowledge corpus").set_defaults(fn=cmd_ingest)

    doc = sub.add_parser("doctor", help="check that every moving part works")
    doc.add_argument("--live", action="store_true",
                     help="also make a real model call and check it returns parseable JSON")
    doc.set_defaults(fn=cmd_doctor)

    ev = sub.add_parser("eval", help="run the quality gate")
    ev.add_argument("--live", action="store_true",
                    help="use the configured model provider instead of the offline stub")
    ev.add_argument("--models", default=None, metavar="A,B",
                    help="compare several Ollama models side by side, e.g. "
                         "llama3.2,qwen2.5:7b (implies --live)")
    ev.set_defaults(fn=cmd_eval)
    return p


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    return int(args.fn(args))


if __name__ == "__main__":
    raise SystemExit(main())
