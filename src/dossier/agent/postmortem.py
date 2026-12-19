"""Render a resolved incident as a post-mortem, and feed it back to the corpus.

This closes the loop. Today's incident becomes tomorrow's retrievable evidence,
which is the whole reason an incident agent is worth running: the knowledge base
grows from real operations rather than from documents somebody remembered to
write.

The document is assembled from recorded state only. Nothing here calls a model,
so nothing here can invent a detail that did not happen.
"""
from __future__ import annotations

import json
from datetime import UTC, datetime
from typing import Any


def _timeline(events: list[dict[str, Any]]) -> list[str]:
    if not events:
        return []
    lines = ["## Timeline", ""]
    t0 = events[0]["ts"]
    for e in events:
        offset = int(e["ts"] - t0)
        detail = ", ".join(
            f"{k}={v}" for k, v in e.items()
            if k not in {"ts", "step"} and v not in (None, [], "", False)
        )
        lines.append(f"- `+{offset:>4}s` **{e['step']}**{(' — ' + detail) if detail else ''}")
    return [*lines, ""]


def render_postmortem(state: dict[str, Any], *, record: Any = None) -> str:
    triage = state.get("triage") or {}
    proposal = state.get("proposal") or {}
    analysis = state.get("analysis") or {}
    events = state.get("events") or []
    approval = state.get("approval") or {}
    citations = state.get("citations") or []

    created = getattr(record, "created_at", None) or (events[0]["ts"] if events else None)
    date = datetime.fromtimestamp(created, UTC).strftime("%d %B %Y") if created else "unknown date"
    title = state.get("title") or getattr(record, "title", "Untitled incident")

    lines: list[str] = [
        f"# Post-mortem: {title}",
        "",
        f"**Date:** {date}  ",
        f"**Severity:** {triage.get('severity', 'unknown')}  ",
        f"**Component:** {triage.get('component', 'unknown')}  ",
        f"**Outcome:** {_outcome(state)}",
        "",
        "## Summary",
        "",
        triage.get("summary") or "No triage summary was recorded.",
        "",
        "## Reported symptoms",
        "",
        (state.get("description") or "").strip() or "No description was recorded.",
        "",
    ]

    lines += _timeline(events)

    hypotheses = state.get("hypotheses") or []
    if hypotheses:
        lines += ["## Hypotheses considered", ""]
        for i, h in enumerate(hypotheses, 1):
            lines.append(f"{i}. **{h.get('cause', 'unknown')}** "
                         f"(confidence: {h.get('confidence', 'unknown')})")
            if h.get("evidence_needed"):
                lines.append(f"   - Check: {h['evidence_needed']}")
        lines.append("")

    if analysis.get("ran"):
        lines += [
            "## Computed evidence",
            "",
            "Produced by code the agent wrote and executed in an isolated sandbox "
            f"(no network, read-only filesystem, non-root) in {analysis.get('duration_ms', 0)}ms.",
            "",
            "```json",
            json.dumps(analysis.get("parsed"), indent=2) if analysis.get("parsed")
            else (analysis.get("stdout") or "").strip(),
            "```",
            "",
        ]
    elif analysis.get("rejected_reason"):
        lines += ["## Computed evidence", "",
                  f"No analysis was run: {analysis['rejected_reason']}", ""]

    if proposal:
        lines += [
            "## Proposed remediation",
            "",
            proposal.get("proposed_fix", "none recorded"),
            "",
            f"**Rationale:** {proposal.get('rationale', 'none recorded')}",
            "",
            f"**Risk:** {proposal.get('risk', 'unknown')}",
            "",
            f"**Rollback:** {proposal.get('rollback', 'none recorded')}",
            "",
        ]

    lines += ["## Decision", ""]
    if approval:
        lines.append(f"- **{str(approval.get('decision', 'none')).capitalize()}** "
                     f"by {approval.get('approver', 'unknown')}")
        if approval.get("note"):
            lines.append(f"- Note: {approval['note']}")
    else:
        lines.append("- No human decision was recorded.")
    lines.append("")
    lines.append("The agent proposed this change. It did not apply it; applying a change "
                 "is a human action outside this tool.")
    lines.append("")

    if citations:
        lines += ["## Sources consulted", ""]
        lines += [f"- `[source:{c}]`" for c in citations]
        lines.append("")

    findings = state.get("guardrail_findings") or []
    if findings:
        lines += ["## Guardrail activity", ""]
        for f in findings:
            matched = f", matched: {', '.join(f['matched'])}" if f.get("matched") else ""
            lines.append(f"- **{f.get('rule')}** ({f.get('action')}): {f.get('detail')}{matched}")
        lines.append("")

    lines += ["---", "",
              "_Generated from recorded incident state. No model was called to write this "
              "document, so every statement above reflects what the run actually did._"]
    return "\n".join(lines)


def _outcome(state: dict[str, Any]) -> str:
    return {
        "approved": "Proposal approved by a human reviewer",
        "rejected": "Proposal rejected by a human reviewer",
        "blocked": "Blocked by guardrails before investigation",
        "failed": "Investigation failed",
        "awaiting_approval": "Awaiting human decision",
    }.get(str(state.get("phase")), str(state.get("phase", "unknown")))
