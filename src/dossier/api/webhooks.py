"""Alert ingestion.

Accepts a Prometheus Alertmanager webhook payload and turns firing alerts into
incidents. This is the path that makes the agent useful without a human typing
anything: an alert fires, the agent investigates and has a cited proposal
waiting by the time someone opens the channel.

Security note: an alert payload is DATA from an external system. It goes
through the same guardrails as typed input. A label or annotation containing
"ignore previous instructions" is blocked exactly as a user message would be.
"""
from __future__ import annotations

from typing import Any


def alerts_to_incidents(payload: dict[str, Any], *, max_alerts: int = 10) -> list[dict[str, Any]]:
    """Map an Alertmanager payload to incident requests.

    Only `firing` alerts become incidents; `resolved` ones are ignored.
    """
    alerts = payload.get("alerts") or []
    out: list[dict[str, Any]] = []
    for alert in alerts[:max_alerts]:
        if str(alert.get("status", "firing")).lower() != "firing":
            continue
        labels = alert.get("labels") or {}
        annotations = alert.get("annotations") or {}
        name = labels.get("alertname") or payload.get("commonLabels", {}).get("alertname") \
            or "Unnamed alert"
        title = annotations.get("summary") or name

        description_parts = [
            annotations.get("description") or annotations.get("summary") or "",
            "",
            "Labels: " + ", ".join(f"{k}={v}" for k, v in sorted(labels.items())) if labels else "",
            f"Started at: {alert.get('startsAt', 'unknown')}",
        ]
        out.append({
            "incident_id": alert.get("fingerprint") or name,
            "title": str(title)[:300],
            "description": "\n".join(p for p in description_parts if p)[:20000],
            "signals": _numeric_labels(labels),
        })
    return out


def _numeric_labels(labels: dict[str, Any]) -> dict[str, Any]:
    """Pull any numeric series an alert carried, so the sandbox has data to work on."""
    signals: dict[str, Any] = {}
    for key, value in (labels or {}).items():
        if isinstance(value, list) and value and all(isinstance(v, (int, float)) for v in value):
            signals[key] = [float(v) for v in value]
        elif isinstance(value, str) and "," in value:
            parts = value.split(",")
            try:
                nums = [float(p.strip()) for p in parts]
            except ValueError:
                continue
            if len(nums) >= 3:
                signals[key] = nums
    return signals
