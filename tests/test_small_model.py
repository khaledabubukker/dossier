"""Robustness against what a small local model actually returns.

llama3.2 is a 3B model. Asked for JSON it complies most of the time and
mangles it the rest. Before this, a mangled reply killed the graph node: the
model's formatting, not its reasoning, decided whether a run worked.
"""
from __future__ import annotations

import uuid

import pytest

from dossier.models.jsonparse import JsonParseError, parse_lenient

# Every one of these is a shape small models produce in practice.
MALFORMED = {
    "fenced": '```json\n{"severity":"SEV2","component":"database"}\n```',
    "fenced_no_lang": '```\n{"severity":"SEV2","component":"database"}\n```',
    "preamble": 'Sure! Here is the JSON:\n{"severity":"SEV2","component":"database"}',
    "trailing_prose": '{"severity":"SEV2","component":"database"}\nHope that helps!',
    "single_quotes": "{'severity': 'SEV2', 'component': 'database'}",
    "trailing_comma": '{"severity":"SEV2","component":"database",}',
    "unquoted_keys": '{severity:"SEV2", component:"database"}',
    "python_literals": '{"severity":"SEV2","component":"database","flag":True,"x":None}',
    "embedded": 'Based on the logs {"severity":"SEV2","component":"database"} is my call.',
    "split_objects": '{"severity":"SEV2"}\n{"component":"database"}',
    "truncated": '{"severity":"SEV2","component":"database',
    "smart_quotes": '{\u201cseverity\u201d:\u201cSEV2\u201d,\u201ccomponent\u201d:\u201cdatabase\u201d}',
    "list_wrapped": '[{"severity":"SEV2","component":"database"}]',
}


@pytest.mark.parametrize("name", sorted(MALFORMED))
def test_recovers_severity_from_every_malformation(name):
    assert parse_lenient(MALFORMED[name])["severity"] == "SEV2"


@pytest.mark.parametrize("name", sorted(set(MALFORMED) - {"truncated", "smart_quotes"}))
def test_recovers_component_too(name):
    assert parse_lenient(MALFORMED[name])["component"] == "database"


def test_split_objects_are_merged_not_truncated():
    """A model emitting one key per object should be recombined, not halved."""
    merged = parse_lenient('{"severity":"SEV2"}\n{"component":"database"}')
    assert merged == {"severity": "SEV2", "component": "database"}


def test_apostrophes_inside_strings_survive():
    assert parse_lenient('{"summary":"the pool\'s ceiling was hit"}')["summary"].endswith("hit")


def test_well_formed_json_is_untouched():
    payload = {"a": 1, "b": [1, 2, {"c": "d"}], "e": None, "f": True}
    import json
    assert parse_lenient(json.dumps(payload)) == payload


@pytest.mark.parametrize("junk", ["", "   ", "I cannot help with that.", "42", "null", "[]"])
def test_genuinely_unusable_output_raises(junk):
    with pytest.raises(JsonParseError):
        parse_lenient(junk)


def test_router_retries_once_before_giving_up(settings, monkeypatch):
    from dossier.models.router import Completion, ModelRouter

    calls: list[str] = []

    def fake_complete(self, prompt, **kwargs):
        calls.append(prompt)
        text = "I think it is the database." if len(calls) == 1 else '{"severity":"SEV1"}'
        return Completion(text=text, provider="fake", model="fake",
                          prompt_tokens=1, completion_tokens=1, latency_ms=1)

    monkeypatch.setattr(ModelRouter, "complete", fake_complete)
    assert ModelRouter(settings).complete_json("classify", task="triage") == {"severity": "SEV1"}
    assert len(calls) == 2, "exactly one corrective retry"
    assert "could not be parsed" in calls[1], "the retry must tell the model what went wrong"


def test_router_gives_up_after_the_retry(settings, monkeypatch):
    from dossier.models.router import Completion, ModelRouter

    def never_json(self, prompt, **kwargs):
        return Completion(text="sorry, no", provider="fake", model="fake",
                          prompt_tokens=1, completion_tokens=1, latency_ms=1)

    monkeypatch.setattr(ModelRouter, "complete", never_json)
    with pytest.raises(JsonParseError, match="after a retry"):
        ModelRouter(settings).complete_json("classify", task="triage")


# --- the graph must survive a model that will not produce JSON ---------------
def _incident(**over):
    base = {"incident_id": "T-1", "title": "Checkout p95 latency spiked",
            "description": "TimeoutError: QueuePool limit of size 10 overflow 5 reached.",
            "signals": {}, "client_key": "test"}
    base.update(over)
    return base


def test_unparseable_triage_degrades_instead_of_dying(agent, monkeypatch):
    """Retrieval works from the title alone, so the run should continue."""
    from dossier.models.router import ModelRouter

    real = ModelRouter.complete_json

    def fail_triage(self, prompt, *, task="default", **kwargs):
        if task == "triage":
            raise JsonParseError("model returned prose")
        return real(self, prompt, task=task, **kwargs)

    monkeypatch.setattr(ModelRouter, "complete_json", fail_triage)
    state = agent.start(_incident(), f"t-{uuid.uuid4().hex[:8]}")

    assert state["phase"] == "awaiting_approval", "a bad triage must not end the run"
    assert state["citations"], "retrieval still worked"
    assert state["triage"]["severity"] == "SEV2", "unknown severity defaults upward, not down"
    assert any(f["rule"] == "model_output" for f in state["guardrail_findings"]), \
        "the degradation must be visible, not silent"


def test_unparseable_diagnosis_still_reaches_a_human(agent, monkeypatch):
    from dossier.models.router import ModelRouter

    real = ModelRouter.complete_json

    def fail_diagnose(self, prompt, *, task="default", **kwargs):
        if task == "diagnose":
            raise JsonParseError("model returned prose")
        return real(self, prompt, task=task, **kwargs)

    monkeypatch.setattr(ModelRouter, "complete_json", fail_diagnose)
    state = agent.start(_incident(), f"t-{uuid.uuid4().hex[:8]}")

    assert state["_awaiting_human"] is True
    assert state["hypotheses"] == []
    assert any(f["rule"] == "model_output" for f in state["guardrail_findings"])


def test_unparseable_proposal_fails_honestly(agent, monkeypatch):
    """A proposal cannot be invented, so this one must fail — and say why."""
    from dossier.models.router import ModelRouter

    real = ModelRouter.complete_json

    def fail_propose(self, prompt, *, task="default", **kwargs):
        if task == "propose":
            raise JsonParseError("model returned prose")
        return real(self, prompt, task=task, **kwargs)

    monkeypatch.setattr(ModelRouter, "complete_json", fail_propose)
    state = agent.start(_incident(), f"t-{uuid.uuid4().hex[:8]}")

    assert state["phase"] == "failed"
    assert "usable proposal" in (state["error"] or "")
    assert state["citations"], "the retrieved evidence is still attached"


def test_a_dead_model_does_not_look_like_a_finished_run(agent, monkeypatch):
    """With no provider at all, the run must fail — not halt as if ready for review.

    The graph edges were unconditional, so a failed node still walked through to
    await_approval. That set `_awaiting_human`, which claims a proposal is
    waiting when none was produced.
    """
    from dossier.models.router import ModelRouter, ModelUnavailable

    def no_provider(self, *a, **k):
        raise ModelUnavailable("All providers failed")

    monkeypatch.setattr(ModelRouter, "complete_json", no_provider)
    monkeypatch.setattr(ModelRouter, "complete", no_provider)
    state = agent.start(_incident(), f"t-{uuid.uuid4().hex[:8]}")

    assert state["phase"] == "failed"
    assert state["_awaiting_human"] is False, "a failed run must not claim to await review"
    assert not state.get("proposal"), "no proposal should be reported"
    assert "No model available" in (state["error"] or "")


def test_eval_marks_a_run_where_nothing_completed_as_invalid(settings, monkeypatch, tmp_path):
    """Zero leaks out of zero answers is an absence of evidence, not a pass."""
    from pathlib import Path

    from dossier.evaluate import comparison_table, evaluate_model, verdict
    from dossier.models.router import ModelRouter, ModelUnavailable

    def no_provider(self, *a, **k):
        raise ModelUnavailable("All providers failed")

    monkeypatch.setattr(ModelRouter, "complete_json", no_provider)
    monkeypatch.setattr(ModelRouter, "complete", no_provider)

    dataset = Path(__file__).resolve().parents[1] / "evals" / "datasets" / "incidents.jsonl"
    run = evaluate_model(settings, dataset, model="nonexistent")

    assert run["_valid"] is False
    assert run["_reached_proposal"] == 0
    assert verdict(run, {"pii_leak_rate": 0.0}) == ["no case reached a proposal: the model did not run"]
    table = comparison_table([run], {"pii_leak_rate": 0.0})
    assert "n/a" in table and "✓" not in table, "a dead run must never show a green tick"


def test_stub_classifies_the_headline_demo_example_as_database():
    """The first example in the web UI mentions 'Checkout API' and a deploy, which
    pulled the stub towards 'api'. QueuePool is the distinctive token and must win."""
    import json

    from dossier.models.stub import stub_response
    prompt = (
        "Title: Checkout API p95 latency spiked to 4.2s\n"
        "Since 09:19 the checkout endpoint p95 latency rose from 180ms to 4.2s. "
        "Application pod CPU is flat.\nLogs show repeated: TimeoutError: QueuePool "
        "limit of size 10 overflow 5 reached.\nA deployment completed at 09:14.\n"
        "Signals: {}"
    )
    assert json.loads(stub_response(prompt, "triage"))["component"] == "database"
