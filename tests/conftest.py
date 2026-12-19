import os
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))
os.environ.setdefault("DOSSIER_STUB_LLM", "1")

import pytest  # noqa: E402

from dossier.config import load_settings  # noqa: E402


@pytest.fixture
def settings(tmp_path):
    s = load_settings(ROOT / "config" / "settings.yaml")
    # Isolate every test run from real data. learned_dir matters: without it a
    # document the app learned at runtime leaks into retrieval tests and makes
    # them depend on whatever happened on this machine before.
    s.raw["rag"]["sqlite_path"] = str(tmp_path / "vectors.db")
    s.raw["rag"]["learned_dir"] = str(tmp_path / "learned")
    s.raw["checkpoints"]["sqlite_path"] = str(tmp_path / "checkpoints.db")
    s.raw["observability"]["trace_path"] = str(tmp_path / "traces.jsonl")
    s.raw.setdefault("incidents", {})["sqlite_path"] = str(tmp_path / "incidents.db")
    return s


@pytest.fixture
def agent(settings):
    from dossier.agent.graph import IncidentAgent
    a = IncidentAgent(settings)
    a.rag.ingest_dir()
    return a
