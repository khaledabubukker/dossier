"""Append-only JSONL tracing for latency, tokens and indicative cost."""
from __future__ import annotations

import json
import threading
import time
from pathlib import Path
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from ..config import Settings
    from ..models.router import Completion

_LOCK = threading.Lock()


def _trace_path(s: Settings) -> Path:
    p = s.resolve_path("observability.trace_path", "./data/traces.jsonl")
    p.parent.mkdir(parents=True, exist_ok=True)
    return p


def emit(s: Settings, event: str, **fields: Any) -> None:
    if not s.get("observability.trace", True):
        return
    row = {"ts": time.time(), "event": event, **fields}
    with _LOCK, _trace_path(s).open("a", encoding="utf-8") as fh:
        fh.write(json.dumps(row, default=str) + "\n")


def record_llm_call(s: Settings, *, task: str, completion: Completion) -> None:
    rate = float(s.get(f"observability.cost_per_1k_tokens_usd.{completion.provider}", 0.0) or 0.0)
    emit(
        s, "llm_call",
        task=task,
        provider=completion.provider,
        model=completion.model,
        prompt_tokens=completion.prompt_tokens,
        completion_tokens=completion.completion_tokens,
        latency_ms=completion.latency_ms,
        # Indicative only. Verify against the provider's pricing page.
        est_cost_usd=round(completion.total_tokens / 1000 * rate, 6),
    )


def read_traces(s: Settings, limit: int = 200) -> list[dict]:
    p = _trace_path(s)
    if not p.exists():
        return []
    lines = p.read_text(encoding="utf-8").splitlines()[-limit:]
    out = []
    for line in lines:
        try:
            out.append(json.loads(line))
        except json.JSONDecodeError:
            continue
    return out


def usage_summary(s: Settings) -> dict[str, Any]:
    calls = [t for t in read_traces(s, limit=10000) if t.get("event") == "llm_call"]
    return {
        "calls": len(calls),
        "total_tokens": sum(c.get("prompt_tokens", 0) + c.get("completion_tokens", 0) for c in calls),
        "est_cost_usd": round(sum(c.get("est_cost_usd", 0.0) for c in calls), 4),
        "avg_latency_ms": round(sum(c.get("latency_ms", 0) for c in calls) / len(calls), 1) if calls else 0,
        "note": "Cost is indicative, from the config block, not a provider invoice.",
    }
