"""Multi-model router.

No model runs inside this container. Every provider here is a network call:
  - local-ollama -> a model served by Ollama on the host or a sidecar
  - openai / anthropic -> that vendor's public API
  - oci-genai -> Oracle Cloud Infrastructure Generative AI (hosts Cohere,
    Meta, xAI and OpenAI's open-weight gpt-oss models; verify the model id
    against Oracle's "Models by Region" page before relying on it)

The router tries providers in the configured fallback order and records
tokens and latency for every call.
"""
from __future__ import annotations

import os
import time
from dataclasses import dataclass
from typing import Any

import httpx

from ..config import Settings
from ..config import settings as default_settings
from ..obs.trace import emit, record_llm_call
from .jsonparse import JsonParseError, parse_lenient


class ModelUnavailable(RuntimeError):
    """No configured provider could serve the request."""


@dataclass
class Completion:
    text: str
    provider: str
    model: str
    prompt_tokens: int
    completion_tokens: int
    latency_ms: int

    @property
    def total_tokens(self) -> int:
        return self.prompt_tokens + self.completion_tokens


def _approx_tokens(text: str) -> int:
    """Rough token estimate when a provider does not report usage."""
    return max(1, len(text) // 4)


class ModelRouter:
    def __init__(self, settings: Settings | None = None, client: httpx.Client | None = None) -> None:
        self.s = settings or default_settings()
        self._client = client
        self._stub = os.environ.get("DOSSIER_STUB_LLM") == "1"

    # ---------------------------------------------------------------- public
    def complete(
        self,
        prompt: str,
        *,
        task: str = "default",
        system: str | None = None,
        max_tokens: int = 1024,
        temperature: float = 0.1,
    ) -> Completion:
        if self._stub:
            result = self._stub_completion(prompt, task)
            record_llm_call(self.s, task=task, completion=result)
            return result

        order = self._provider_order(task)
        errors: list[str] = []
        for name in order:
            cfg = self.s.get(f"models.router.providers.{name}")
            if not cfg:
                errors.append(f"{name}: not configured")
                continue
            try:
                started = time.perf_counter()
                result = self._dispatch(name, cfg, prompt, system, max_tokens, temperature)
                result.latency_ms = int((time.perf_counter() - started) * 1000)
                record_llm_call(self.s, task=task, completion=result)
                return result
            except Exception as exc:  # noqa: BLE001 - we deliberately try the next provider
                errors.append(f"{name}: {type(exc).__name__}: {exc}")
                continue
        raise ModelUnavailable("All providers failed -> " + " | ".join(errors))

    def complete_json(self, prompt: str, *, task: str = "default", system: str | None = None,
                      max_tokens: int = 1024) -> dict[str, Any]:
        """Ask for JSON, repair what a small model actually returns, retry once.

        A 3B model's formatting should not decide whether the run works, so
        the parser repairs the common malformations (see models.jsonparse). If
        even that fails, one corrective retry costs far less than a dead node.
        """
        guard = "\nRespond with a single valid JSON object and nothing else."
        raw = self.complete(prompt + guard, task=task, system=system,
                            max_tokens=max_tokens, temperature=0.0).text
        try:
            return parse_lenient(raw)
        except JsonParseError as first_error:
            emit(self.s, "json_retry", task=task, sample=raw[:200])
            retry = (
                f"{prompt}\n\nYour previous reply could not be parsed as JSON. "
                f"It began:\n{raw[:300]}\n\n"
                "Reply again with ONLY a JSON object. Start with { and end with }. "
                "No explanation, no code fence, no text before or after."
            )
            raw2 = self.complete(retry, task=task, system=system,
                                 max_tokens=max_tokens, temperature=0.0).text
            try:
                return parse_lenient(raw2)
            except JsonParseError as second_error:
                raise JsonParseError(
                    f"model did not return usable JSON after a retry "
                    f"({first_error}; then {second_error})"
                ) from second_error

    # --------------------------------------------------------------- private
    def _provider_order(self, task: str) -> list[str]:
        override = self.s.get(f"models.task_overrides.{task}")
        order = list(self.s.get("models.router.fallback_order", []) or [])
        if override:
            order = [override] + [p for p in order if p != override]
        return order or [str(self.s.get("models.router.default", "local-ollama"))]

    def _http(self, timeout: float) -> httpx.Client:
        return self._client or httpx.Client(timeout=timeout)

    def _dispatch(self, name: str, cfg: dict, prompt: str, system: str | None,
                  max_tokens: int, temperature: float) -> Completion:
        kind = cfg.get("kind", name)
        if kind == "ollama":
            return self._ollama(name, cfg, prompt, system, max_tokens, temperature)
        if kind == "openai":
            return self._openai(name, cfg, prompt, system, max_tokens, temperature)
        if kind == "anthropic":
            return self._anthropic(name, cfg, prompt, system, max_tokens, temperature)
        if kind == "oci":
            raise ModelUnavailable(
                "oci-genai provider is declared but not wired. Add the OCI SDK call "
                "and verify the model id on Oracle's Models by Region page."
            )
        raise ModelUnavailable(f"Unknown provider kind: {kind}")

    def _ollama(self, name, cfg, prompt, system, max_tokens, temperature) -> Completion:
        base = str(cfg.get("base_url", "http://localhost:11434")).rstrip("/")
        model = str(cfg["model"])
        payload = {
            "model": model,
            "prompt": prompt,
            "system": system or "",
            "stream": False,
            "options": {"temperature": temperature, "num_predict": max_tokens},
        }
        with self._http(float(cfg.get("timeout_s", 120))) as c:
            r = c.post(f"{base}/api/generate", json=payload)
            r.raise_for_status()
            data = r.json()
        return Completion(
            text=data.get("response", ""),
            provider=name,
            model=model,
            prompt_tokens=int(data.get("prompt_eval_count") or _approx_tokens(prompt)),
            completion_tokens=int(data.get("eval_count") or 0),
            latency_ms=0,
        )

    def _openai(self, name, cfg, prompt, system, max_tokens, temperature) -> Completion:
        key = self.s.secret(cfg.get("api_key_env"))
        if not key:
            raise ModelUnavailable(f"{cfg.get('api_key_env')} is not set")
        model = str(cfg["model"])
        messages = ([{"role": "system", "content": system}] if system else []) + [
            {"role": "user", "content": prompt}
        ]
        with self._http(float(cfg.get("timeout_s", 60))) as c:
            r = c.post(
                "https://api.openai.com/v1/chat/completions",
                headers={"Authorization": f"Bearer {key}"},
                json={"model": model, "messages": messages,
                      "max_tokens": max_tokens, "temperature": temperature},
            )
            r.raise_for_status()
            data = r.json()
        usage = data.get("usage", {})
        return Completion(
            text=data["choices"][0]["message"]["content"],
            provider=name, model=model,
            prompt_tokens=int(usage.get("prompt_tokens", _approx_tokens(prompt))),
            completion_tokens=int(usage.get("completion_tokens", 0)),
            latency_ms=0,
        )

    def _anthropic(self, name, cfg, prompt, system, max_tokens, temperature) -> Completion:
        key = self.s.secret(cfg.get("api_key_env"))
        if not key:
            raise ModelUnavailable(f"{cfg.get('api_key_env')} is not set")
        model = str(cfg["model"])
        body: dict[str, Any] = {
            "model": model,
            "max_tokens": max_tokens,
            "temperature": temperature,
            "messages": [{"role": "user", "content": prompt}],
        }
        if system:
            body["system"] = system
        with self._http(float(cfg.get("timeout_s", 60))) as c:
            r = c.post(
                "https://api.anthropic.com/v1/messages",
                headers={"x-api-key": key, "anthropic-version": "2023-06-01"},
                json=body,
            )
            r.raise_for_status()
            data = r.json()
        usage = data.get("usage", {})
        text = "".join(b.get("text", "") for b in data.get("content", []) if b.get("type") == "text")
        return Completion(
            text=text, provider=name, model=model,
            prompt_tokens=int(usage.get("input_tokens", _approx_tokens(prompt))),
            completion_tokens=int(usage.get("output_tokens", 0)),
            latency_ms=0,
        )

    def _stub_completion(self, prompt: str, task: str) -> Completion:
        """Deterministic offline model, used by tests, CI and the demo fallback."""
        from .stub import stub_response
        text = stub_response(prompt, task)
        return Completion(text=text, provider="stub", model="stub-v1",
                          prompt_tokens=_approx_tokens(prompt),
                          completion_tokens=_approx_tokens(text), latency_ms=1)
