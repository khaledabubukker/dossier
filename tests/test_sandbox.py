import pytest

from dossier.sandbox.runner import SandboxRunner, extract_code, static_check

ALLOWED = {"json", "math", "statistics", "re", "datetime", "collections", "itertools"}


@pytest.mark.parametrize("code,expected_fragment", [
    ("import socket", "socket"),
    ("import os\nos.system('id')", "os"),
    ("__import__('os')", "__import__"),
    ("eval('1+1')", "eval"),
    ("exec('x=1')", "exec"),
    ("open('/etc/passwd').read()", "open() outside /tmp"),
    ("import subprocess", "subprocess"),
    ("import requests", "requests"),
    ("import pickle", "pickle"),
    ("import ctypes", "ctypes"),
])
def test_dangerous_code_rejected(code, expected_fragment):
    violations = static_check(code, ALLOWED)
    assert any(expected_fragment in v for v in violations), violations


def test_legitimate_analysis_passes_static_check():
    code = "import json, statistics\nprint(json.dumps({'m': statistics.mean(DATA)}))"
    assert static_check(code, ALLOWED) == []


def test_extract_code_from_fenced_block():
    assert extract_code("text\n```python\nx = 1\n```\nmore") == "x = 1"


def test_runner_rejects_before_execution(settings):
    result = SandboxRunner(settings).run("import socket")
    assert result.ok is False
    assert "rejected" in (result.rejected_reason or "").lower()
    assert result.violations


def test_runner_refuses_to_run_in_process_when_disabled(settings):
    settings.raw["sandbox"]["backend"] = "disabled"
    result = SandboxRunner(settings).run("print(1)")
    assert result.ok is False
    assert "disabled" in (result.rejected_reason or "").lower()
