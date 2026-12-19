"""Background execution of incident runs.

Why this exists: a real model call chain (triage, diagnose, codegen, propose)
takes minutes on a local CPU model. A synchronous HTTP request would time out
long before the run finished, so POST /incidents returns immediately and the
client polls. LangGraph checkpoints after every node, so each poll shows real
progress rather than a spinner.
"""
from __future__ import annotations

import logging
import threading
from concurrent.futures import ThreadPoolExecutor
from typing import Any

from ..agent.graph import IncidentAgent
from ..store.incidents import IncidentIndex

log = logging.getLogger("dossier.runner")


class IncidentRunner:
    def __init__(self, agent: IncidentAgent, index: IncidentIndex, max_workers: int = 4) -> None:
        self.agent = agent
        self.index = index
        self._pool = ThreadPoolExecutor(max_workers=max_workers,
                                        thread_name_prefix="incident")
        self._inflight: set[str] = set()
        self._lock = threading.Lock()

    def is_running(self, thread_id: str) -> bool:
        with self._lock:
            return thread_id in self._inflight

    def submit(self, payload: dict[str, Any], thread_id: str) -> None:
        with self._lock:
            self._inflight.add(thread_id)
        self._pool.submit(self._run, payload, thread_id)

    def submit_resume(self, thread_id: str, approval: dict[str, Any]) -> None:
        with self._lock:
            self._inflight.add(thread_id)
        self._pool.submit(self._resume, thread_id, approval)

    # ----------------------------------------------------------------- work
    def _run(self, payload: dict[str, Any], thread_id: str) -> None:
        try:
            state = self.agent.start(payload, thread_id)
            self.index.update_from_state(thread_id, state)
        except Exception as exc:  # noqa: BLE001 - a failed run must not kill the worker
            log.exception("incident run failed: %s", thread_id)
            self.index.set_phase(thread_id, "failed", f"{type(exc).__name__}: {exc}")
        finally:
            with self._lock:
                self._inflight.discard(thread_id)

    def _resume(self, thread_id: str, approval: dict[str, Any]) -> None:
        try:
            state = self.agent.resume(thread_id, approval)
            self.index.update_from_state(thread_id, state)
        except Exception as exc:  # noqa: BLE001
            log.exception("incident resume failed: %s", thread_id)
            self.index.set_phase(thread_id, "failed", f"{type(exc).__name__}: {exc}")
        finally:
            with self._lock:
                self._inflight.discard(thread_id)

    def shutdown(self) -> None:
        self._pool.shutdown(wait=False, cancel_futures=True)
