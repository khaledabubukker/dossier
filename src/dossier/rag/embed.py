"""Pluggable embedders. No torch, so the image stays small and the free demo boots.

  hash   -> deterministic, offline, zero-dependency. Good for CI and the demo.
  ollama -> nomic-embed-text on the local Ollama server.
  openai -> text-embedding-3-small.
"""
from __future__ import annotations

import hashlib
import re
from typing import Protocol

import httpx
import numpy as np

from ..config import Settings
from ..config import settings as default_settings

_TOKEN_RE = re.compile(r"[a-z0-9_]+")


class Embedder(Protocol):
    dimensions: int
    def embed(self, texts: list[str]) -> np.ndarray: ...


class HashEmbedder:
    """Hashed bag-of-words with sublinear term weighting.

    Not a semantic model: it matches on shared vocabulary. That is enough for
    runbook lookup in a demo, and it makes CI deterministic and free. Switch
    `embeddings.provider` to ollama or openai for real semantic retrieval.
    """

    def __init__(self, dimensions: int = 384) -> None:
        self.dimensions = dimensions

    def _vec(self, text: str) -> np.ndarray:
        v = np.zeros(self.dimensions, dtype=np.float32)
        tokens = _TOKEN_RE.findall(text.lower())
        if not tokens:
            return v
        counts: dict[str, int] = {}
        for t in tokens:
            if len(t) > 2:
                counts[t] = counts.get(t, 0) + 1
        for token, n in counts.items():
            h = int.from_bytes(hashlib.blake2b(token.encode(), digest_size=8).digest(), "big")
            idx = h % self.dimensions
            sign = 1.0 if (h >> 63) & 1 else -1.0
            v[idx] += sign * (1.0 + np.log(n))
        norm = float(np.linalg.norm(v))
        return v / norm if norm else v

    def embed(self, texts: list[str]) -> np.ndarray:
        return np.vstack([self._vec(t) for t in texts]) if texts else np.zeros((0, self.dimensions),
                                                                              dtype=np.float32)


class OllamaEmbedder:
    def __init__(self, base_url: str, model: str, dimensions: int) -> None:
        self.base_url = base_url.rstrip("/")
        self.model = model
        self.dimensions = dimensions

    def embed(self, texts: list[str]) -> np.ndarray:
        out = []
        with httpx.Client(timeout=60) as c:
            for t in texts:
                r = c.post(f"{self.base_url}/api/embeddings", json={"model": self.model, "prompt": t})
                r.raise_for_status()
                out.append(np.asarray(r.json()["embedding"], dtype=np.float32))
        arr = np.vstack(out) if out else np.zeros((0, self.dimensions), dtype=np.float32)
        self.dimensions = arr.shape[1] if arr.size else self.dimensions
        return _normalise(arr)


class OpenAIEmbedder:
    def __init__(self, api_key: str, model: str, dimensions: int) -> None:
        self.api_key = api_key
        self.model = model
        self.dimensions = dimensions

    def embed(self, texts: list[str]) -> np.ndarray:
        if not texts:
            return np.zeros((0, self.dimensions), dtype=np.float32)
        with httpx.Client(timeout=60) as c:
            r = c.post("https://api.openai.com/v1/embeddings",
                       headers={"Authorization": f"Bearer {self.api_key}"},
                       json={"model": self.model, "input": texts})
            r.raise_for_status()
            data = r.json()["data"]
        arr = np.vstack([np.asarray(d["embedding"], dtype=np.float32) for d in data])
        self.dimensions = arr.shape[1]
        return _normalise(arr)


def _normalise(arr: np.ndarray) -> np.ndarray:
    if arr.size == 0:
        return arr
    norms = np.linalg.norm(arr, axis=1, keepdims=True)
    norms[norms == 0] = 1.0
    return arr / norms


def build_embedder(settings: Settings | None = None) -> Embedder:
    s = settings or default_settings()
    provider = str(s.get("embeddings.provider", "hash"))
    dims = int(s.get("embeddings.dimensions", 384))
    if provider == "ollama":
        base = str(s.get("models.router.providers.local-ollama.base_url", "http://localhost:11434"))
        return OllamaEmbedder(base, str(s.get("embeddings.ollama_model", "nomic-embed-text")), dims)
    if provider == "openai":
        key = s.secret("OPENAI_API_KEY")
        if not key:
            return HashEmbedder(dims)   # graceful downgrade, never a hard crash
        return OpenAIEmbedder(key, str(s.get("embeddings.openai_model", "text-embedding-3-small")), dims)
    return HashEmbedder(dims)
