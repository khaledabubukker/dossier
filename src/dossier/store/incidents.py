"""Durable incident index.

LangGraph checkpoints hold the full state of one thread, but they cannot answer
"what incidents are open?" without knowing every thread id. This small table is
that index: it survives restarts, and it is what the history view and the CLI
list from.
"""
from __future__ import annotations

import sqlite3
import time
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Any

TERMINAL = {"approved", "rejected", "blocked", "failed"}


@dataclass
class IncidentRecord:
    thread_id: str
    incident_id: str
    title: str
    phase: str
    severity: str | None = None
    component: str | None = None
    risk: str | None = None
    awaiting_human: bool = False
    error: str | None = None
    source: str = "api"          # api | webhook | cli
    created_at: float = 0.0
    updated_at: float = 0.0

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


class IncidentIndex:
    def __init__(self, path: Path) -> None:
        self.path = path
        self.path.parent.mkdir(parents=True, exist_ok=True)
        with self._conn() as c:
            c.execute("""
                CREATE TABLE IF NOT EXISTS incidents (
                    thread_id      TEXT PRIMARY KEY,
                    incident_id    TEXT NOT NULL,
                    title          TEXT NOT NULL,
                    phase          TEXT NOT NULL,
                    severity       TEXT,
                    component      TEXT,
                    risk           TEXT,
                    awaiting_human INTEGER NOT NULL DEFAULT 0,
                    error          TEXT,
                    source         TEXT NOT NULL DEFAULT 'api',
                    created_at     REAL NOT NULL,
                    updated_at     REAL NOT NULL
                )
            """)
            c.execute("CREATE INDEX IF NOT EXISTS idx_incidents_updated ON incidents(updated_at DESC)")
            c.execute("CREATE INDEX IF NOT EXISTS idx_incidents_phase ON incidents(phase)")

    def _conn(self) -> sqlite3.Connection:
        c = sqlite3.connect(self.path, check_same_thread=False, timeout=30.0)
        c.row_factory = sqlite3.Row
        c.execute("PRAGMA journal_mode=WAL")
        c.execute("PRAGMA busy_timeout=30000")
        return c

    def create(self, record: IncidentRecord) -> IncidentRecord:
        now = time.time()
        record.created_at = record.created_at or now
        record.updated_at = now
        with self._conn() as c:
            c.execute(
                "INSERT OR REPLACE INTO incidents (thread_id, incident_id, title, phase, "
                "severity, component, risk, awaiting_human, error, source, created_at, updated_at) "
                "VALUES (?,?,?,?,?,?,?,?,?,?,?,?)",
                (record.thread_id, record.incident_id, record.title, record.phase,
                 record.severity, record.component, record.risk, int(record.awaiting_human),
                 record.error, record.source, record.created_at, record.updated_at),
            )
        return record

    def update_from_state(self, thread_id: str, state: dict[str, Any]) -> None:
        triage = state.get("triage") or {}
        proposal = state.get("proposal") or {}
        with self._conn() as c:
            c.execute(
                "UPDATE incidents SET phase=?, severity=?, component=?, risk=?, "
                "awaiting_human=?, error=?, updated_at=? WHERE thread_id=?",
                (str(state.get("phase", "unknown")), triage.get("severity"),
                 triage.get("component"), proposal.get("risk"),
                 int(bool(state.get("_awaiting_human"))), state.get("error"),
                 time.time(), thread_id),
            )

    def set_phase(self, thread_id: str, phase: str, error: str | None = None) -> None:
        with self._conn() as c:
            c.execute("UPDATE incidents SET phase=?, error=?, updated_at=? WHERE thread_id=?",
                      (phase, error, time.time(), thread_id))

    def get(self, thread_id: str) -> IncidentRecord | None:
        with self._conn() as c:
            row = c.execute("SELECT * FROM incidents WHERE thread_id=?", (thread_id,)).fetchone()
        return _to_record(row) if row else None

    def list(self, *, limit: int = 50, phase: str | None = None,
             open_only: bool = False) -> list[IncidentRecord]:
        sql = "SELECT * FROM incidents"
        clauses, params = [], []
        if phase:
            clauses.append("phase = ?")
            params.append(phase)
        if open_only:
            clauses.append(f"phase NOT IN ({','.join('?' * len(TERMINAL))})")
            params.extend(sorted(TERMINAL))
        if clauses:
            sql += " WHERE " + " AND ".join(clauses)
        sql += " ORDER BY updated_at DESC LIMIT ?"
        params.append(limit)
        with self._conn() as c:
            return [_to_record(r) for r in c.execute(sql, params).fetchall()]

    def stats(self) -> dict[str, Any]:
        with self._conn() as c:
            rows = c.execute("SELECT phase, COUNT(*) n FROM incidents GROUP BY phase").fetchall()
            total = c.execute("SELECT COUNT(*) FROM incidents").fetchone()[0]
        by_phase = {r["phase"]: r["n"] for r in rows}
        return {
            "total": total,
            "by_phase": by_phase,
            "open": sum(n for p, n in by_phase.items() if p not in TERMINAL),
            "awaiting_approval": by_phase.get("awaiting_approval", 0),
        }


def _to_record(row: sqlite3.Row) -> IncidentRecord:
    return IncidentRecord(
        thread_id=row["thread_id"], incident_id=row["incident_id"], title=row["title"],
        phase=row["phase"], severity=row["severity"], component=row["component"],
        risk=row["risk"], awaiting_human=bool(row["awaiting_human"]), error=row["error"],
        source=row["source"], created_at=row["created_at"], updated_at=row["updated_at"],
    )
