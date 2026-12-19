from __future__ import annotations

from typing import Any

from pydantic import BaseModel, Field


class IncidentRequest(BaseModel):
    title: str = Field(min_length=3, max_length=300)
    description: str = Field(min_length=10, max_length=20000)
    signals: dict[str, Any] = Field(default_factory=dict)
    incident_id: str | None = None


class ApprovalRequest(BaseModel):
    decision: str = Field(pattern="^(approve|reject)$")
    approver: str = Field(min_length=1, max_length=120)
    note: str = Field(default="", max_length=2000)


class IncidentResponse(BaseModel):
    thread_id: str
    phase: str
    awaiting_human: bool
    running: bool = False
    triage: dict[str, Any] | None = None
    hypotheses: list[dict[str, Any]] = Field(default_factory=list)
    analysis: dict[str, Any] | None = None
    proposal: dict[str, Any] | None = None
    citations: list[str] = Field(default_factory=list)
    guardrail_findings: list[dict[str, Any]] = Field(default_factory=list)
    events: list[dict[str, Any]] = Field(default_factory=list)
    approval: dict[str, Any] | None = None
    error: str | None = None


class IncidentSummary(BaseModel):
    thread_id: str
    incident_id: str
    title: str
    phase: str
    severity: str | None = None
    component: str | None = None
    risk: str | None = None
    awaiting_human: bool = False
    source: str = "api"
    created_at: float = 0.0
    updated_at: float = 0.0


class IncidentList(BaseModel):
    incidents: list[IncidentSummary]
    stats: dict[str, Any]


class WebhookResponse(BaseModel):
    accepted: int
    ignored: int
    thread_ids: list[str]
