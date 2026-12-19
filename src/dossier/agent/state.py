"""Agent state. Everything here is checkpointed, so a run can pause and resume."""
from __future__ import annotations

from enum import StrEnum
from typing import Annotated, Any, TypedDict

from langgraph.graph.message import add_messages  # noqa: F401  (re-exported for callers)


class Phase(StrEnum):
    RECEIVED = "received"
    TRIAGED = "triaged"
    RETRIEVED = "retrieved"
    DIAGNOSED = "diagnosed"
    ANALYSED = "analysed"
    AWAITING_APPROVAL = "awaiting_approval"
    APPROVED = "approved"
    REJECTED = "rejected"
    BLOCKED = "blocked"
    FAILED = "failed"


def _last(a: Any, b: Any) -> Any:
    """Reducer: later writes win."""
    return b if b is not None else a


def _extend(a: list | None, b: list | None) -> list:
    return (a or []) + (b or [])


class IncidentState(TypedDict, total=False):
    # -- input
    incident_id: str
    title: str
    description: str
    signals: dict[str, Any]           # metrics, counts, log samples
    client_key: str

    # -- pipeline
    phase: str
    triage: dict[str, Any]
    citations: list[str]
    context: str
    hypotheses: list[dict[str, Any]]
    analysis: dict[str, Any]
    proposal: dict[str, Any]

    # -- control
    guardrail_findings: Annotated[list[dict[str, Any]], _extend]
    events: Annotated[list[dict[str, Any]], _extend]
    error: str | None

    # -- human in the loop
    approval: dict[str, Any] | None   # {decision, approver, note, ts}
