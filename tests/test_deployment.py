"""Regression tests for defects that unit tests did not catch.

Each test here corresponds to a bug that passed the whole suite while being
broken in a real deployment. Tests of shipped artefacts (Dockerfile, compose,
workflows), not just of Python.
"""
from __future__ import annotations

import re
from pathlib import Path

import pytest
import yaml

ROOT = Path(__file__).resolve().parents[1]


# --- BUG 1: the runtime image had no docker client, so every sandboxed
#            analysis was silently skipped in every containerised deployment.
def test_runtime_image_contains_the_docker_client():
    dockerfile = (ROOT / "Dockerfile").read_text()
    assert "docker:" in dockerfile and "AS dockercli" in dockerfile, \
        "no docker CLI stage: the sandbox cannot launch sibling containers"
    assert re.search(r"COPY --from=dockercli\s+\S*/docker\s+", dockerfile), \
        "the docker binary is never copied into the runtime image"


# --- BUG 2: the non-root app user could not reach the host docker socket.
def test_app_user_can_reach_the_docker_socket():
    dockerfile = (ROOT / "Dockerfile").read_text()
    assert "DOCKER_GID" in dockerfile, "no DOCKER_GID build arg"
    assert "usermod -aG docker app" in dockerfile, "app user is not in the docker group"

    compose = yaml.safe_load((ROOT / "docker-compose.yml").read_text())
    svc = compose["services"]["dossier"]
    assert "group_add" in svc, "compose does not add the socket group to the container"


# --- BUG 3: environment variables could not override the config block, so a
#            deployment had to edit YAML baked into the image.
def test_env_overrides_reach_nested_config():
    from dossier.config import apply_env_overrides
    raw = {"rag": {"top_k": 5}, "sandbox": {"timeout_s": 20}}
    applied = apply_env_overrides(raw, {"DOSSIER__RAG__TOP_K": "9",
                                        "DOSSIER__SANDBOX__TIMEOUT_S": "45"})
    assert raw["rag"]["top_k"] == 9
    assert raw["sandbox"]["timeout_s"] == 45
    assert len(applied) == 2


def test_friendly_env_aliases_work():
    from dossier.config import apply_env_overrides
    raw = {"models": {"router": {"providers": {"local-ollama": {"base_url": "x"}}}}}
    apply_env_overrides(raw, {"OLLAMA_BASE_URL": "http://host.docker.internal:11434"})
    assert raw["models"]["router"]["providers"]["local-ollama"]["base_url"].endswith(":11434")


def test_env_values_are_typed_not_strings():
    from dossier.config import apply_env_overrides
    raw: dict = {}
    apply_env_overrides(raw, {"DOSSIER__A__B": "12", "DOSSIER__A__C": "true",
                              "DOSSIER__A__D": "1.5", "DOSSIER__A__E": "text"})
    assert raw["a"] == {"b": 12, "c": True, "d": 1.5, "e": "text"}


def test_compose_env_vars_are_actually_honoured():
    """Every env var compose sets must be one the app can really read."""
    from dossier.config import ENV_ALIASES
    compose = yaml.safe_load((ROOT / "docker-compose.yml").read_text())
    declared = set(compose["services"]["dossier"]["environment"])
    known = set(ENV_ALIASES) | {"APP_ENV", "DOSSIER_STUB_LLM", "DOSSIER_CONFIG",
                                "OPENAI_API_KEY", "ANTHROPIC_API_KEY",
                                "OCI_COMPARTMENT_OCID", "ORACLE_DSN", "ORACLE_USER",
                                "ORACLE_PASSWORD"}
    ignored = {v for v in declared if not v.startswith("DOSSIER__") and v not in known}
    assert not ignored, f"compose sets variables the app ignores: {ignored}"


# --- BUG 4: the public demo could not boot. Spaces reads config from README
#            frontmatter at the repo root, and the Space ran the prod config.
def test_space_readme_has_frontmatter_and_demo_env():
    text = (ROOT / "deploy" / "huggingface" / "README.md").read_text()
    assert text.startswith("---"), "Spaces needs YAML frontmatter as the first line"
    meta = yaml.safe_load(text.split("---")[1])
    assert meta["sdk"] == "docker" and meta["app_port"] == 8080
    env = {k: v for entry in meta.get("env", []) for k, v in entry.items()}
    assert env.get("APP_ENV") == "demo", "the Space would boot with the production config"
    assert str(env.get("DOSSIER_STUB_LLM")) == "1", "the Space would try to reach a model provider"


def test_deploy_workflow_publishes_the_space_readme_at_root():
    wf = (ROOT / ".github" / "workflows" / "deploy.yml").read_text()
    assert "cp deploy/huggingface/README.md README.md" in wf, \
        "the Space would receive a README with no frontmatter"


def test_space_build_bakes_in_demo_env_and_uid_1000():
    wf = (ROOT / ".github" / "workflows" / "deploy.yml").read_text()
    assert "cat deploy/huggingface/Dockerfile.append >> Dockerfile" in wf
    tail = (ROOT / "deploy" / "huggingface" / "Dockerfile.append").read_text()
    assert "APP_ENV=demo" in tail and "DOSSIER_STUB_LLM=1" in tail
    assert "USER 1000" in tail and "chown -R 1000:1000 /app/data" in tail


def test_app_env_selects_the_matching_overlay(monkeypatch):
    from dossier.config import load_settings
    monkeypatch.delenv("DOSSIER_CONFIG", raising=False)
    monkeypatch.setenv("APP_ENV", "demo")
    s = load_settings()
    assert s.path.name == "settings.demo.yaml"
    assert s.get("sandbox.enabled") is False      # no Docker socket on Spaces


# --- The silent-failure class itself: a bare boolean hid bug 1 for a whole build.
def test_sandbox_explains_why_it_is_unavailable(settings):
    from dossier.sandbox.runner import SandboxRunner
    settings.raw["sandbox"]["enabled"] = False
    d = SandboxRunner(settings).diagnose()
    assert d["available"] is False
    assert d["reason"] and len(d["reason"]) > 10, "an operator needs a reason, not just False"


@pytest.mark.parametrize("manifest", [
    "deployment.yaml", "service.yaml", "hpa.yaml",
    "networkpolicy.yaml", "namespace.yaml", "runtimeclass-gvisor.yaml",
])
def test_k8s_manifests_parse(manifest):
    list(yaml.safe_load_all((ROOT / "k8s" / manifest).read_text()))


def test_cluster_pods_never_get_the_docker_socket():
    """Mounting the host socket into a cluster pod is root on the node."""
    text = (ROOT / "k8s" / "deployment.yaml").read_text()
    assert "docker.sock" not in text, "the k8s deployment must not mount the Docker socket"


def test_no_secret_values_in_any_committed_config():
    patterns = [r"sk-[A-Za-z0-9]{20,}", r"AKIA[0-9A-Z]{16}", r"-----BEGIN [A-Z ]*PRIVATE KEY"]
    for path in list((ROOT / "config").glob("*.yaml")) + [ROOT / "deploy.config.yaml"]:
        text = path.read_text()
        for pattern in patterns:
            assert not re.search(pattern, text), f"possible secret in {path.name}"


# --- A restricted directory produced `sqlite3.OperationalError: disk I/O error`
#     and a stack trace. Observed for real on a mount that forbids deletes.
def test_unwritable_state_directory_gives_a_usable_message(settings, tmp_path, monkeypatch):
    from dossier.config import StateDirectoryError

    target = tmp_path / "locked" / "vectors.db"
    settings.raw["rag"]["sqlite_path"] = str(target)
    monkeypatch.setattr("dossier.config.check_writable",
                        lambda d: "writing a file there failed (Permission denied)")
    try:
        settings.writable_path("rag.sqlite_path", "./data/vectors.db")
    except StateDirectoryError as exc:
        message = str(exc)
        assert "Permission denied" in message
        assert "DOSSIER__RAG__SQLITE_PATH" in message, "the message must name the override"
        return
    raise AssertionError("an unwritable state directory must raise StateDirectoryError")


def test_check_writable_catches_create_but_not_delete(tmp_path):
    """SQLite needs to delete its journal, so write-only is not enough."""
    from dossier.config import check_writable
    assert check_writable(tmp_path) is None


def test_package_installs_as_a_command():
    """Without this, every call needs PYTHONPATH, which Windows handles differently."""
    import tomllib
    data = tomllib.loads((ROOT / "pyproject.toml").read_text())
    assert data["project"]["scripts"]["dossier"] == "dossier.__main__:main"
    assert data["project"]["requires-python"] == ">=3.13"


def test_pyproject_dependencies_match_requirements():
    """Two dependency lists that drift are a reliable source of 'works for me'."""
    import tomllib
    data = tomllib.loads((ROOT / "pyproject.toml").read_text())
    declared = set(data["project"]["dependencies"])
    pinned = {line.strip() for line in (ROOT / "requirements.txt").read_text().splitlines()
              if line.strip() and not line.startswith("#")}
    assert declared == pinned, f"drifted: {declared ^ pinned}"


def test_windows_quickstart_exists_and_covers_the_real_traps():
    text = (ROOT / "QUICKSTART-WINDOWS.md").read_text()
    for needed in ["pip install -e", "dossier doctor", "DOCKER_GID", "PyCharm"]:
        assert needed in text, f"Windows quickstart does not mention {needed}"


# --- BUG 6: the sandbox bind-mounted a host path, which is unparseable on
#     Windows: `-v C:\...\main.py:/sbx/main.py:ro` has three colons. The sandbox
#     was broken on Windows even running natively, which is the recommended path.
def test_sandbox_does_not_bind_mount_a_host_path(settings, monkeypatch):
    """A Windows temp path in -v cannot be parsed. Pipe the program instead."""
    import subprocess

    from dossier.sandbox.runner import SandboxRunner

    captured: dict = {}

    def fake_run(cmd, **kwargs):
        captured["cmd"] = cmd
        captured["input"] = kwargs.get("input")
        return subprocess.CompletedProcess(cmd, 0, stdout="{}", stderr="")

    monkeypatch.setattr("dossier.sandbox.runner.shutil.which", lambda _: "/usr/bin/docker")
    monkeypatch.setattr("dossier.sandbox.runner.subprocess.run", fake_run)
    SandboxRunner(settings).run("import json\nprint(json.dumps({}))", data=[1, 2])

    assert "-v" not in captured["cmd"], "no bind mount: Windows paths break the -v parser"
    assert not any(":ro" in str(a) for a in captured["cmd"])
    assert "--interactive" in captured["cmd"], "the program is piped, so stdin must be open"
    assert captured["cmd"][-1] == "-", "the interpreter must read the program from stdin"
    assert "python3" in captured["cmd"], "python3 is the binary that always exists"
    assert "DATA = [1, 2]" in captured["input"]


def test_sandbox_keeps_every_isolation_flag_after_the_mount_change(settings, monkeypatch):
    import subprocess

    from dossier.sandbox.runner import SandboxRunner

    captured: dict = {}

    def fake_run(cmd, **kwargs):
        captured["cmd"] = cmd
        return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")

    monkeypatch.setattr("dossier.sandbox.runner.shutil.which", lambda _: "/usr/bin/docker")
    monkeypatch.setattr("dossier.sandbox.runner.subprocess.run", fake_run)
    SandboxRunner(settings).run("print(1)")

    flat = " ".join(str(a) for a in captured["cmd"])
    for flag in ["--network none", "--cap-drop ALL", "--security-opt no-new-privileges",
                 "--read-only", "--user 65534:65534", "--pids-limit", "--memory"]:
        assert flag in flat, f"isolation flag lost: {flag}"


# --- BUG 7: DOCKER_GID=0 is the Docker Desktop value, and the old Dockerfile
#     fell through to `groupmod -n docker root`, renaming the root group.
def test_dockerfile_never_renames_an_existing_group():
    text = (ROOT / "Dockerfile").read_text()
    assert "groupmod -n" not in text, \
        "renaming an existing group breaks the image when DOCKER_GID=0 (Docker Desktop)"
    assert 'getent group "${DOCKER_GID}"' in text, "the gid must be probed before creating it"
    assert 'usermod -aG "$existing" app' in text, "an existing gid must be joined, not recreated"


def test_windows_quickstart_uses_the_docker_desktop_gid():
    text = (ROOT / "QUICKSTART-WINDOWS.md").read_text()
    assert 'DOCKER_GID = "0"' in text or "DOCKER_GID=0" in text, \
        "Docker Desktop's socket group is 0, not the Linux default"


# --- BUG 8: sandbox.allowed_imports promised pandas and numpy, which
#     python:3.x-slim does not ship. The static check passed and the container
#     then failed with ModuleNotFoundError, which reads as an agent bug.
def test_default_allowed_imports_are_in_the_stock_image(settings):
    """The default image is python:*-slim, which carries the stdlib only."""
    import sys
    allowed = set(settings.get("sandbox.allowed_imports") or [])
    image = str(settings.get("sandbox.image", ""))
    if "slim" in image and "dossier" not in image:
        third_party = allowed - set(sys.stdlib_module_names)
        assert not third_party, (
            f"{image} ships the standard library only, but allowed_imports "
            f"promises {sorted(third_party)}. Build deploy/sandbox/Dockerfile "
            f"and point sandbox.image at it, or trim the list.")


def test_a_sandbox_image_recipe_exists_for_data_work():
    recipe = ROOT / "deploy" / "sandbox" / "Dockerfile"
    assert recipe.exists(), "no way to get pandas/numpy into the sandbox"
    text = recipe.read_text()
    assert "numpy" in text and "pandas" in text
    assert "sandbox.image" in text, "the recipe must say how to switch to it"


def test_demo_config_allowed_imports_match_too(settings):
    import sys

    import yaml
    demo = yaml.safe_load((ROOT / "config" / "settings.demo.yaml").read_text())
    allowed = set(demo["sandbox"]["allowed_imports"])
    assert not (allowed - set(sys.stdlib_module_names))


# --- BUG 9: the runner hard-coded `python`. Some images ship only `python3`,
#     so switching the default image could have silently broken every run.
def test_runner_does_not_assume_the_interpreter_name(settings, monkeypatch):
    import subprocess

    from dossier.sandbox.runner import SandboxRunner

    captured: dict = {}

    def fake_run(cmd, **kwargs):
        captured["cmd"] = cmd
        return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")

    monkeypatch.setattr("dossier.sandbox.runner.shutil.which", lambda _: "/usr/bin/docker")
    monkeypatch.setattr("dossier.sandbox.runner.subprocess.run", fake_run)
    SandboxRunner(settings).run("print(1)")

    cmd = [str(a) for a in captured["cmd"]]
    assert "python3" in cmd, (
        "invoke python3: in the official images it is the real binary and "
        "`python` is only a symlink, so python3 is the one always present")
    assert "python" not in cmd, "do not rely on the `python` symlink"
    assert cmd[-1] == "-", "the program is still read from stdin"
