"""BM25 lexical scoring, fused with vector scores (hybrid retrieval).

Why this exists: a distinctive term like `QueuePool` or `OOMKilled` is the single
strongest signal in an incident report, and a bag-of-words embedding dilutes it
among common words. BM25 weights rare terms heavily, which is exactly what we
want. Fusing the two mirrors what Oracle AI Database 26ai does natively with
hybrid vector search, so local behaviour matches production behaviour.
"""
from __future__ import annotations

import math
import re
from collections import Counter

_TOKEN_RE = re.compile(r"[A-Za-z_][A-Za-z0-9_]*")

K1 = 1.5    # term-frequency saturation
B = 0.75    # length normalisation


def tokenize(text: str) -> list[str]:
    """Split on word boundaries and also on camelCase, so QueuePool -> queue, pool."""
    out: list[str] = []
    for raw in _TOKEN_RE.findall(text):
        out.append(raw.lower())
        parts = re.findall(r"[A-Z]+(?![a-z])|[A-Z][a-z]+|[a-z]+|\d+", raw)
        if len(parts) > 1:
            out.extend(p.lower() for p in parts)
    return [t for t in out if len(t) > 1]


class BM25Index:
    def __init__(self, doc_ids: list[str], texts: list[str]) -> None:
        self.doc_ids = doc_ids
        self.tokens = [tokenize(t) for t in texts]
        self.lengths = [len(t) for t in self.tokens]
        self.avg_len = (sum(self.lengths) / len(self.lengths)) if self.lengths else 0.0
        self.freqs = [Counter(t) for t in self.tokens]
        df: Counter[str] = Counter()
        for counter in self.freqs:
            df.update(counter.keys())
        n = max(1, len(self.tokens))
        self.idf = {
            term: math.log(1 + (n - count + 0.5) / (count + 0.5))
            for term, count in df.items()
        }

    def score(self, query: str) -> dict[str, float]:
        q_terms = tokenize(query)
        scores: dict[str, float] = {}
        for i, doc_id in enumerate(self.doc_ids):
            freq, length, total = self.freqs[i], self.lengths[i], 0.0
            for term in q_terms:
                tf = freq.get(term, 0)
                if not tf:
                    continue
                idf = self.idf.get(term, 0.0)
                denom = tf + K1 * (1 - B + B * (length / self.avg_len if self.avg_len else 1))
                total += idf * (tf * (K1 + 1)) / denom
            if total > 0:
                scores[doc_id] = total
        return scores


def reciprocal_rank_fusion(
    rankings: list[list[str]], *, k: int = 60, weights: list[float] | None = None
) -> dict[str, float]:
    """Combine ranked id lists. RRF needs no score calibration between systems."""
    weights = weights or [1.0] * len(rankings)
    fused: dict[str, float] = {}
    for ranking, weight in zip(rankings, weights, strict=False):
        for rank, doc_id in enumerate(ranking, start=1):
            fused[doc_id] = fused.get(doc_id, 0.0) + weight / (k + rank)
    return fused
