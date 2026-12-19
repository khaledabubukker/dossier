"""Sandboxed execution of agent-written code.

Threat model
------------
The code executed here is written by a language model, which may have been
influenced by text in logs, tickets or user input. Treat it as hostile.

Defence in depth, every layer enforced by configuration, not by trust:
  1. Static deny-list on imports and dangerous builtins, before execution.
  2. A fresh container per run. Nothing persists between runs.
  3. No network at all (`--network none`).
  4. Read-only root filesystem; only a small tmpfs is writable.
  5. Non-root user, all Linux capabilities dropped, no privilege escalation.
  6. CPU, memory and PID limits, so a fork bomb or a memory bomb cannot
     affect the host.
  7. A hard wall-clock timeout; the container is killed, not asked to stop.
  8. Output truncated, so a huge print cannot exhaust memory upstream.

Layer 1 is a convenience that gives a fast, clear error. It is NOT the
security boundary. The container is the boundary. Never run this backend
with `backend: disabled` outside tests.
"""
from __future__ import annotations

import json
import re
import shutil
import subprocess
import time
import uuid
from dataclasses import dataclass, field
from typing import Any

from ..config import Settings
from ..config import settings as default_settings
from ..obs.trace import emit


@dataclass
class SandboxResult:
    ok: bool
    stdout: str = ""
    stderr: str = ""
    exit_code: int | None = None
    duration_ms: int = 0
    rejected_reason: str | None = None
    violations: list[str] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        return {
            "ok": self.ok, "stdout": self.stdout, "stderr": self.stderr,
            "exit_code": self.exit_code, "duration_ms": self.duration_ms,
            "rejected_reason": self.rejected_reason, "violations": self.violations,
        }


# ------------------------------------------------------------ static checks
_FORBIDDEN_PATTERNS: list[tuple[str, str]] = [
    (r"\b__import__\s*\(", "__import__"),
    (r"\beval\s*\(", "eval"),
    (r"\bexec\s*\(", "exec"),
    (r"\bcompile\s*\(", "compile"),
    (r"\bglobals\s*\(\)", "globals()"),
    (r"\bopen\s*\(\s*['\"]/(?!tmp)", "open() outside /tmp"),
    (r"\bsubprocess\b", "subprocess"),
    (r"\bsocket\b", "socket"),
    (r"\brequests\b", "requests"),
    (r"\bhttpx\b", "httpx"),
    (r"\burllib\b", "urllib"),
    (r"\bshutil\s*\.\s*rmtree", "shutil.rmtree"),
    (r"\bos\s*\.\s*(system|popen|exec|fork|remove|unlink|rmdir)", "os process/file call"),
    (r"\bctypes\b", "ctypes"),
    (r"\bpickle\b", "pickle"),
    (r"\bmarshal\b", "marshal"),
    (r"\bsys\s*\.\s*modules", "sys.modules"),
    (r"\bsetattr\s*\(\s*__builtins__", "builtins tampering"),
]

_IMPORT_RE = re.compile(r"^\s*(?:from\s+([A-Za-z_][\w.]*)|import\s+([A-Za-z_][\w.]*))", re.MULTILINE)


def static_check(code: str, allowed_imports: set[str]) -> list[str]:
    violations = [label for pattern, label in _FORBIDDEN_PATTERNS
                  if re.search(pattern, code)]
    for match in _IMPORT_RE.finditer(code):
        module = (match.group(1) or match.group(2) or "").split(".")[0]
        if module and module not in allowed_imports:
            violations.append(f"import not allowed: {module}")
    return sorted(set(violations))


def extract_code(text: str) -> str:
    """Pull python out of a fenced block; models wrap code in prose."""
    fence = re.search(r"```(?:python|py)?\s*\n(.*?)```", text, re.DOTALL)
    return (fence.group(1) if fence else text).strip()


# ----------------------------------------------------------------- runner
class SandboxRunner:
    def __init__(self, settings: Settings | None = None) -> None:
        self.s = settings or default_settings()
        self.backend = str(self.s.get("sandbox.backend", "docker"))
        self.allowed = set(self.s.get("sandbox.allowed_imports", []) or [])
        self.timeout = int(self.s.get("sandbox.timeout_s", 20))
        self.max_output = int(self.s.get("sandbox.max_output_chars", 8000))

    def available(self) -> bool:
        return self.diagnose()["available"]

    def diagnose(self) -> dict[str, Any]:
        """Why the sandbox can or cannot run, in words.

        A bare boolean here caused a silent failure: the runtime image had no
        docker binary, so every analysis was skipped with no explanation
        anywhere. /ready now reports the reason.
        """
        if not self.s.get("sandbox.enabled", True):
            return {"available": False, "reason": "disabled in the config block (sandbox.enabled)"}
        if self.backend == "disabled":
            return {"available": False, "reason": "sandbox.backend is 'disabled'"}
        if self.backend not in {"docker", "gvisor"}:
            return {"available": False, "reason": f"unknown sandbox.backend: {self.backend}"}
        if shutil.which("docker") is None:
            # Two very different situations produce this, so name both rather
            # than assume the reader is in a container.
            return {"available": False,
                    "reason": ("no docker client on PATH. Running natively: install "
                               "Docker Desktop (Windows/macOS) or the docker CLI, and "
                               "make sure it is on PATH. Running in a container: the "
                               "runtime image must include the docker client and mount "
                               "the host socket.")}
        probe = subprocess.run(["docker", "version", "--format", "{{.Server.Version}}"],
                               capture_output=True, text=True, encoding="utf-8",
                               errors="replace", timeout=15, check=False)
        if probe.returncode != 0:
            detail = (probe.stderr or probe.stdout).strip().splitlines()
            hint = detail[-1][:200] if detail else "no detail"
            if "permission denied" in hint.lower():
                hint += (" -- the app user is not in the docker socket's group. "
                         "Set DOCKER_GID to `stat -c '%g' /var/run/docker.sock`.")
            return {"available": False, "reason": f"the docker daemon is unreachable: {hint}"}
        image = str(self.s.get("sandbox.image", "python:3.13-alpine3.25"))
        has_image = subprocess.run(["docker", "image", "inspect", image],
                                   capture_output=True, text=True, encoding="utf-8",
                                   errors="replace", check=False).returncode == 0
        return {
            "available": True,
            "reason": "ready",
            "daemon_version": probe.stdout.strip(),
            "image": image,
            "image_present": has_image,
            "note": None if has_image else f"`docker pull {image}` first, or the first run pays for it",
            "runtime": str(self.s.get("sandbox.runtime", "") or "default"),
        }

    def run(self, code: str, *, data: Any = None) -> SandboxResult:
        code = extract_code(code)
        if not code:
            return SandboxResult(ok=False, rejected_reason="No code supplied")

        violations = static_check(code, self.allowed)
        if violations:
            emit(self.s, "sandbox_rejected", violations=violations)
            return SandboxResult(
                ok=False,
                rejected_reason="Code rejected before execution by the static check.",
                violations=violations,
            )

        if not self.s.get("sandbox.enabled", True) or self.backend == "disabled":
            return SandboxResult(
                ok=False,
                rejected_reason="Sandbox is disabled in the config block; code was not run.",
            )
        if shutil.which("docker") is None:
            return SandboxResult(
                ok=False,
                rejected_reason=("Docker is not available, so agent code cannot be isolated. "
                                 "Refusing to execute it in the application process."),
            )
        return self._run_docker(code, data)

    # ------------------------------------------------------------- private
    def _run_docker(self, code: str, data: Any) -> SandboxResult:
        started = time.perf_counter()
        name = f"dossier-sbx-{uuid.uuid4().hex[:12]}"
        # The program is piped to the interpreter on stdin rather than written to
        # a file and bind-mounted. Two reasons:
        #   1. A Windows temp path makes `-v C:\...\main.py:/sbx/main.py:ro` three
        #      colons, which Docker's -v parser cannot resolve. The mount broke the
        #      sandbox on Windows entirely.
        #   2. No host path is exposed to the container at all, which is simply a
        #      smaller attack surface than a read-only mount.
        # DATA is injected as a literal, so agent code never opens a file or a socket.
        payload = json.dumps(data if data is not None else [])
        program = f"DATA = {payload}\n\n{code}\n"
        try:
            cmd = [
                "docker", "run", "--rm", "--interactive",
                "--name", name,
                "--network", str(self.s.get("sandbox.network", "none")),
                "--memory", f"{int(self.s.get('sandbox.memory_mb', 256))}m",
                "--memory-swap", f"{int(self.s.get('sandbox.memory_mb', 256))}m",
                "--cpus", str(self.s.get("sandbox.cpus", "0.5")),
                "--pids-limit", str(int(self.s.get("sandbox.pids_limit", 64))),
                "--cap-drop", "ALL",
                "--security-opt", "no-new-privileges",
                "--user", "65534:65534",                 # nobody
                "--read-only",
                "--tmpfs", "/tmp:rw,noexec,nosuid,size=16m",
                "-w", "/tmp",
                "-e", "PYTHONDONTWRITEBYTECODE=1",
                "-e", "HOME=/tmp",
            ]
            runtime = str(self.s.get("sandbox.runtime", "") or "")
            if runtime:                                   # e.g. runsc for gVisor in prod
                cmd += ["--runtime", runtime]
            # `python3`, not `python`: in the official images python3 is the real
            # binary and python is a symlink to it, so python3 is the one that is
            # always present. Invoking it directly also avoids depending on a
            # shell being in the image. `-` reads the program from stdin.
            cmd += [str(self.s.get("sandbox.image", "python:3.13-alpine3.25")),
                    "python3", "-I", "-S", "-"]

            try:
                proc = subprocess.run(
                    cmd, input=program, capture_output=True, text=True,
                    # Pin the codec: on Windows text=True would decode with the
                    # locale codepage and mangle anything non-ASCII.
                    encoding="utf-8", errors="replace",
                    timeout=self.timeout, check=False,
                )
                stdout, stderr, code_out = proc.stdout, proc.stderr, proc.returncode
            except subprocess.TimeoutExpired:
                subprocess.run(["docker", "kill", name], capture_output=True, check=False)
                return SandboxResult(
                    ok=False, exit_code=124,
                    rejected_reason=f"Execution exceeded the {self.timeout}s limit and was killed.",
                    duration_ms=int((time.perf_counter() - started) * 1000),
                )

            duration = int((time.perf_counter() - started) * 1000)
            result = SandboxResult(
                ok=(code_out == 0),
                stdout=_truncate(stdout, self.max_output),
                stderr=_truncate(stderr, self.max_output),
                exit_code=code_out,
                duration_ms=duration,
            )
            emit(self.s, "sandbox_run", ok=result.ok, exit_code=code_out, duration_ms=duration)
            return result
        except OSError as exc:
            return SandboxResult(
                ok=False, exit_code=None,
                rejected_reason=f"Could not start the sandbox container: {exc}",
                duration_ms=int((time.perf_counter() - started) * 1000),
            )


def _truncate(text: str, limit: int) -> str:
    if len(text) <= limit:
        return text
    return text[:limit] + f"\n...[truncated, {len(text) - limit} more characters]"
