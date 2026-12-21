import pytest
from fastapi.testclient import TestClient

from tests.test_api import _incident  # noqa: F401  (reuse the payload builder)


@pytest.fixture
def client(monkeypatch, settings, tmp_path):
    from dossier.agent.graph import IncidentAgent
    from dossier.api import main
    from dossier.api.runner import IncidentRunner
    from dossier.store.incidents import IncidentIndex

    settings.raw.setdefault("incidents", {})["sqlite_path"] = str(tmp_path / "incidents.db")
    monkeypatch.setattr(main, "settings", lambda: settings)
    with TestClient(main.app) as c:
        agent = IncidentAgent(settings)
        agent.rag.ingest_dir()
        index = IncidentIndex(tmp_path / "incidents.db")
        main._state.update({"agent": agent, "settings": settings, "index": index,
                            "runner": IncidentRunner(agent, index, max_workers=2)})
        yield c


def test_open_when_no_key_is_configured(client, monkeypatch):
    monkeypatch.delenv("DOSSIER_API_KEY", raising=False)
    assert client.post("/incidents?wait=true", json=_incident()).status_code == 202
    assert client.get("/ready").json()["auth"] == "open"


def test_key_required_on_state_changing_routes(client, monkeypatch):
    monkeypatch.setenv("DOSSIER_API_KEY", "s3cret")
    assert client.post("/incidents?wait=true", json=_incident()).status_code == 401
    assert client.post("/incidents/x/approval",
                       json={"decision": "approve", "approver": "a"}).status_code == 401
    assert client.post("/incidents/x/learn").status_code == 401
    assert client.post("/webhooks/alert", json={"alerts": []}).status_code == 401
    assert client.post("/incidents?wait=true", json=_incident(),
                       headers={"X-API-Key": "wrong"}).status_code == 401


def test_correct_key_accepted_as_header_or_bearer(client, monkeypatch):
    monkeypatch.setenv("DOSSIER_API_KEY", "s3cret")
    ok = client.post("/incidents?wait=true", json=_incident(), headers={"X-API-Key": "s3cret"})
    assert ok.status_code == 202
    hook = client.post("/webhooks/alert", json={"alerts": []},
                       headers={"Authorization": "Bearer s3cret"})
    assert hook.status_code != 401


def test_health_and_ui_stay_public(client, monkeypatch):
    monkeypatch.setenv("DOSSIER_API_KEY", "s3cret")
    assert client.get("/health").status_code == 200
    assert client.get("/ready").status_code == 200
