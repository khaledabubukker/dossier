"""Loads the single config block (config/settings.yaml) plus environment secrets.

Nothing project-specific is hard-coded anywhere else in this codebase.
Secrets are read from the environment by NAME; they never appear in YAML.
"""
from __future__ import annotations

import os
from dataclasses import dataclass, field
from functools import lru_cache
from pathlib import Path
from typing import Any

import yaml

REPO_ROOT = Path(__file__).resolve().parents[2]
DEFAULT_CONFIG = REPO_ROOT / "config" / "settings.yaml"

# Friendly aliases, so common deployment knobs do not need the long form.
# Everything else is reachable with DOSSIER__SECTION__KEY (double underscore
# separates levels), which is what makes this deployable without editing YAML
# baked into an image.
ENV_ALIASES: dict[str, str] = {
    "OLLAMA_BASE_URL": "models.router.providers.local-ollama.base_url",
    "OLLAMA_MODEL": "models.router.providers.local-ollama.model",
    "SANDBOX_BACKEND": "sandbox.backend",
    "SANDBOX_IMAGE": "sandbox.image",
    "SANDBOX_RUNTIME": "sandbox.runtime",
    "RAG_STORE": "rag.store",
    "RAG_TOP_K": "rag.top_k",
    "EMBEDDINGS_PROVIDER": "embeddings.provider",
    "LOG_LEVEL": "app.log_level",
    "RATE_LIMIT_RPM": "guardrails.rate_limit.requests_per_minute",
}


class ConfigError(RuntimeError):
    """Raised when the config block is missing or malformed."""


class StateDirectoryError(RuntimeError):
    """Raised when a directory the app must write to is not usable."""


def check_writable(directory: Path) -> str | None:
    """Return a human reason the directory cannot be written to, or None."""
    try:
        directory.mkdir(parents=True, exist_ok=True)
    except OSError as exc:
        return f"the directory could not be created ({exc.strerror or exc})"
    probe = directory / ".dossier-write-probe"
    try:
        probe.write_text("x", encoding="utf-8")
    except OSError as exc:
        return f"writing a file there failed ({exc.strerror or exc})"
    try:
        probe.unlink()
    except OSError as exc:
        # SQLite must delete its journal to finish a transaction, so a
        # directory that allows writes but not deletes still breaks it.
        return (f"files can be created there but not deleted ({exc.strerror or exc}); "
                "SQLite needs both")
    return None


@dataclass(frozen=True)
class Settings:
    raw: dict[str, Any] = field(repr=False)
    path: Path = DEFAULT_CONFIG
    env_overrides: list[str] = field(default_factory=list, repr=False)

    # -- dotted access: settings.get("rag.top_k", 5) -------------------------
    def get(self, dotted: str, default: Any = None) -> Any:
        node: Any = self.raw
        for part in dotted.split("."):
            if not isinstance(node, dict) or part not in node:
                return default
            node = node[part]
        return node

    def require(self, dotted: str) -> Any:
        value = self.get(dotted, _MISSING)
        if value is _MISSING:
            raise ConfigError(f"Missing required config key: {dotted}")
        return value

    # -- secrets come from env, by name ---------------------------------------
    def secret(self, env_name: str | None) -> str | None:
        if not env_name:
            return None
        return os.environ.get(env_name) or None

    def resolve_path(self, dotted: str, default: str) -> Path:
        value = str(self.get(dotted, default))
        p = Path(value)
        return p if p.is_absolute() else (REPO_ROOT / p).resolve()

    def writable_path(self, dotted: str, default: str) -> Path:
        """Resolve a path the app must write to, and fail with a usable message.

        SQLite reports an unwritable directory as `disk I/O error`, which sends
        the reader looking for a disk fault rather than a permission. Check it
        up front and say which directory and which setting.
        """
        path = self.resolve_path(dotted, default)
        problem = check_writable(path.parent)
        if problem:
            raise StateDirectoryError(
                f"Cannot write to {path.parent} (needed for {dotted}): {problem}. "
                f"Point it elsewhere with DOSSIER__{dotted.upper().replace('.', '__')}"
                f"=<path>, or grant write access to that directory."
            )
        return path

    @property
    def app_name(self) -> str:
        return str(self.get("app.name", "app"))

    @property
    def env(self) -> str:
        return str(os.environ.get("APP_ENV") or self.get("app.env", "local"))

    @property
    def is_prod(self) -> bool:
        return self.env == "prod"


_MISSING = object()


def _default_config_path() -> Path:
    """DOSSIER_CONFIG wins. Otherwise APP_ENV picks an overlay if one exists.

    This is what lets the public demo boot correctly with a single
    APP_ENV=demo, instead of needing a file path baked into the image.
    """
    explicit = os.environ.get("DOSSIER_CONFIG")
    if explicit:
        return Path(explicit)
    env = os.environ.get("APP_ENV")
    if env:
        overlay = REPO_ROOT / "config" / f"settings.{env}.yaml"
        if overlay.exists():
            return overlay
    return DEFAULT_CONFIG


def _coerce(value: str) -> Any:
    low = value.strip().lower()
    if low in {"true", "false"}:
        return low == "true"
    if low in {"null", "none", ""}:
        return None
    try:
        return int(value)
    except ValueError:
        pass
    try:
        return float(value)
    except ValueError:
        return value


def _set_dotted(raw: dict[str, Any], dotted: str, value: Any) -> None:
    parts = dotted.split(".")
    node = raw
    for part in parts[:-1]:
        nxt = node.get(part)
        if not isinstance(nxt, dict):
            nxt = {}
            node[part] = nxt
        node = nxt
    node[parts[-1]] = value


def apply_env_overrides(raw: dict[str, Any], environ: dict[str, str] | None = None) -> list[str]:
    """Overlay environment variables onto the config block.

    Two forms, both applied here:
      DOSSIER__RAG__TOP_K=8                  -> rag.top_k
      RAG_TOP_K=8                            -> rag.top_k   (alias, see ENV_ALIASES)

    Secrets are NOT handled here: they stay out of the config entirely and are
    read by name through Settings.secret().
    """
    env = dict(os.environ if environ is None else environ)
    applied: list[str] = []

    for alias, dotted in ENV_ALIASES.items():
        if alias in env and env[alias] != "":
            _set_dotted(raw, dotted, _coerce(env[alias]))
            applied.append(f"{alias} -> {dotted}")

    for key, value in env.items():
        if not key.startswith("DOSSIER__"):
            continue
        dotted = key[len("DOSSIER__"):].lower().replace("__", ".")
        if not dotted:
            continue
        _set_dotted(raw, dotted, _coerce(value))
        applied.append(f"{key} -> {dotted}")

    return applied


def load_settings(path: str | Path | None = None) -> Settings:
    cfg_path = Path(path) if path else _default_config_path()
    if not cfg_path.exists():
        raise ConfigError(f"Config block not found at {cfg_path}")
    with cfg_path.open("r", encoding="utf-8") as fh:
        raw = yaml.safe_load(fh) or {}
    if not isinstance(raw, dict):
        raise ConfigError(f"Config block at {cfg_path} is not a mapping")
    applied = apply_env_overrides(raw)
    _validate(raw)
    settings_obj = Settings(raw=raw, path=cfg_path)
    object.__setattr__(settings_obj, "env_overrides", applied)
    return settings_obj


def _validate(raw: dict[str, Any]) -> None:
    for key in ("app", "domain", "models", "rag", "sandbox", "guardrails"):
        if key not in raw:
            raise ConfigError(f"Config block is missing the '{key}' section")
    autonomy = raw.get("domain", {}).get("autonomy")
    if autonomy not in {"propose_only", "approve_required"}:
        raise ConfigError(
            "domain.autonomy must be 'propose_only' or 'approve_required'. "
            "Fully autonomous remediation is deliberately not supported."
        )
    # Fail loudly if a secret value was pasted into the config block.
    for name in raw.get("secrets", []) or []:
        if not isinstance(name, str) or "=" in name or len(name) > 64:
            raise ConfigError("secrets must be a list of NAMES only, never values")


@lru_cache(maxsize=1)
def settings() -> Settings:
    return load_settings()
