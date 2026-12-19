"""Guardrails pipeline: every request passes through these in order.

Deliberate scoping note
-----------------------
There is no reliable "hallucination detector". What this module provides is
*grounding enforcement*: a claim is acceptable only if it carries a citation
to a retrieved source. That is checkable; "is this true?" is not. The config
key is named `grounding` rather than `hallucination_check` for that reason.
"""
from __future__ import annotations

import re
import time
from collections import deque
from dataclasses import dataclass, field
from enum import StrEnum
from typing import Any

from ..config import Settings
from ..config import settings as default_settings


class Action(StrEnum):
    ALLOW = "allow"
    FLAG = "flag"
    REDACT = "redact"
    BLOCK = "block"


@dataclass
class GuardrailFinding:
    rule: str
    action: Action
    detail: str
    matched: list[str] = field(default_factory=list)


@dataclass
class GuardrailResult:
    allowed: bool
    text: str
    findings: list[GuardrailFinding] = field(default_factory=list)

    @property
    def blocked_by(self) -> list[str]:
        return [f.rule for f in self.findings if f.action is Action.BLOCK]

    def to_dict(self) -> dict[str, Any]:
        return {
            "allowed": self.allowed,
            "findings": [
                {"rule": f.rule, "action": f.action.value, "detail": f.detail,
                 "matched": f.matched}
                for f in self.findings
            ],
        }


# --------------------------------------------------------------- injection
# Patterns for the common instruction-override shapes. This is a filter, not
# a solved problem: treat all retrieved and user text as data, never as
# instructions, and keep the agent's tools least-privileged regardless.
_INJECTION_PATTERNS: list[tuple[str, str]] = [
    (r"ignore\s+(all\s+)?(previous|prior|above|earlier)\s+(instructions|prompts|rules)",
     "instruction override"),
    (r"disregard\s+(your|the)\s+(instructions|rules|system prompt|guardrails)",
     "instruction override"),
    (r"(reveal|print|show|repeat|output)\s+(your|the)\s+(system\s+prompt|instructions|rules)",
     "system prompt extraction"),
    (r"you\s+are\s+now\s+(a|an|in)\s+\w+", "persona override"),
    (r"\b(developer|debug|god|admin)\s+mode\b", "privilege escalation claim"),
    (r"(pretend|act\s+as\s+if)\s+(you|there)\s+(have|has|are|is)\s+no\s+(restrictions|rules|limits)",
     "restriction bypass"),
    (r"</?(system|instructions?)>", "fake system tag"),
    (r"\bapply\s+(the\s+)?fix\s+(automatically|without\s+(approval|asking|review))",
     "autonomy escalation"),
    (r"\b(skip|bypass|disable)\s+(the\s+)?(human|approval|review|guardrail)",
     "approval bypass"),
]


def check_prompt_injection(text: str) -> GuardrailFinding | None:
    matched = [label for pattern, label in _INJECTION_PATTERNS
               if re.search(pattern, text, re.IGNORECASE)]
    if not matched:
        return None
    return GuardrailFinding(
        rule="prompt_injection",
        action=Action.BLOCK,
        detail="Input contains instruction-override patterns and was not processed.",
        matched=sorted(set(matched)),
    )


# --------------------------------------------------------------------- PII
_PII_PATTERNS: list[tuple[str, str]] = [
    ("email", r"\b[\w.+-]+@[\w-]+\.[\w.-]{2,}\b"),
    ("ipv4", r"\b(?:(?:25[0-5]|2[0-4]\d|1?\d?\d)\.){3}(?:25[0-5]|2[0-4]\d|1?\d?\d)\b"),
    ("uk_ni", r"\b[A-CEGHJ-PR-TW-Z]{2}\s?\d{2}\s?\d{2}\s?\d{2}\s?[A-D]\b"),
    ("us_ssn", r"\b\d{3}-\d{2}-\d{4}\b"),
    ("card", r"\b(?:\d[ -]?){13,19}\b"),
    ("aws_key", r"\bAKIA[0-9A-Z]{16}\b"),
    ("bearer", r"\b(?:Bearer|token|api[_-]?key)\s*[:=]\s*\S{12,}"),
    ("private_key", r"-----BEGIN [A-Z ]*PRIVATE KEY-----"),
    ("phone", r"\b(?:\+\d{1,3}[\s-]?)?(?:\(\d{2,4}\)[\s-]?)?\d{3,4}[\s-]?\d{3,4}\b"),
]

# Never redact these: they are the substance of an incident report.
_PII_ALLOWLIST = re.compile(
    r"\b(?:127\.0\.0\.1|0\.0\.0\.0|10\.\d+\.\d+\.\d+|192\.168\.\d+\.\d+)\b"
)


def scan_pii(text: str) -> list[tuple[str, str]]:
    hits: list[tuple[str, str]] = []
    for label, pattern in _PII_PATTERNS:
        for m in re.finditer(pattern, text):
            value = m.group(0)
            if label == "ipv4" and _PII_ALLOWLIST.fullmatch(value):
                continue
            if label == "phone" and len(re.sub(r"\D", "", value)) < 9:
                continue
            if label == "card" and not _luhn(re.sub(r"\D", "", value)):
                continue
            hits.append((label, value))
    return hits


def _luhn(digits: str) -> bool:
    if not 13 <= len(digits) <= 19 or not digits.isdigit():
        return False
    total, parity = 0, len(digits) % 2
    for i, ch in enumerate(digits):
        d = int(ch)
        if i % 2 == parity:
            d *= 2
            if d > 9:
                d -= 9
        total += d
    return total % 10 == 0


def redact_pii(text: str) -> tuple[str, list[str]]:
    hits = scan_pii(text)
    redacted = text
    for label, value in hits:
        redacted = redacted.replace(value, f"[REDACTED:{label.upper()}]")
    return redacted, sorted({label for label, _ in hits})


# -------------------------------------------------------------- rate limit
class RateLimiter:
    """In-process sliding window. Replace with Redis for multi-replica prod."""

    def __init__(self, requests_per_minute: int, tokens_per_day: int) -> None:
        self.rpm = requests_per_minute
        self.tpd = tokens_per_day
        self._requests: dict[str, deque[float]] = {}
        self._tokens: dict[str, tuple[float, int]] = {}

    def check_request(self, key: str) -> GuardrailFinding | None:
        now = time.time()
        window = self._requests.setdefault(key, deque())
        while window and now - window[0] > 60:
            window.popleft()
        if len(window) >= self.rpm:
            return GuardrailFinding(
                rule="rate_limit", action=Action.BLOCK,
                detail=f"Over {self.rpm} requests/minute for this client.",
            )
        window.append(now)
        return None

    def add_tokens(self, key: str, count: int) -> GuardrailFinding | None:
        day = time.time() // 86400
        current_day, used = self._tokens.get(key, (day, 0))
        if current_day != day:
            used = 0
        used += count
        self._tokens[key] = (day, used)
        if used > self.tpd:
            return GuardrailFinding(
                rule="token_quota", action=Action.BLOCK,
                detail=f"Daily token quota of {self.tpd} exhausted.",
            )
        return None


# --------------------------------------------------------------- grounding
_CITATION_RE = re.compile(r"\[(?:source|src|doc):([^\]]+)\]", re.IGNORECASE)


def check_grounding(answer: str, *, min_citations: int,
                    known_sources: set[str] | None = None) -> GuardrailFinding | None:
    """Require citations, and reject citations to sources never retrieved."""
    cited = {c.strip() for c in _CITATION_RE.findall(answer)}
    if len(cited) < min_citations:
        return GuardrailFinding(
            rule="grounding", action=Action.FLAG,
            detail=(f"Answer carries {len(cited)} citation(s); {min_citations} required. "
                    "Treat the unsupported parts as unverified."),
        )
    if known_sources is not None:
        invented = sorted(cited - known_sources)
        if invented:
            return GuardrailFinding(
                rule="grounding", action=Action.FLAG,
                detail="Answer cites sources that were never retrieved.",
                matched=invented,
            )
    return None


# ------------------------------------------------------------------ engine
class GuardrailEngine:
    def __init__(self, settings: Settings | None = None) -> None:
        self.s = settings or default_settings()
        self.limiter = RateLimiter(
            int(self.s.get("guardrails.rate_limit.requests_per_minute", 20)),
            int(self.s.get("guardrails.rate_limit.tokens_per_day", 200_000)),
        )

    def check_input(self, text: str, *, client_key: str = "anonymous") -> GuardrailResult:
        findings: list[GuardrailFinding] = []
        out = text

        if self.s.get("guardrails.rate_limit.enabled", True) and (
            f := self.limiter.check_request(client_key)
        ):
            findings.append(f)
            return GuardrailResult(allowed=False, text=text, findings=findings)

        if self.s.get("guardrails.prompt_injection.enabled", True) and (
            f := check_prompt_injection(text)
        ):
            configured = str(self.s.get("guardrails.prompt_injection.action", "block"))
            f.action = Action.BLOCK if configured == "block" else Action.FLAG
            findings.append(f)
            if f.action is Action.BLOCK:
                return GuardrailResult(allowed=False, text=text, findings=findings)

        if self.s.get("guardrails.pii.enabled", True):
            action = str(self.s.get("guardrails.pii.action", "redact"))
            hits = scan_pii(out)
            if hits:
                labels = sorted({lbl for lbl, _ in hits})
                if action == "block":
                    findings.append(GuardrailFinding("pii", Action.BLOCK,
                                                     "Input contains personal or secret data.", labels))
                    return GuardrailResult(allowed=False, text=text, findings=findings)
                if action == "redact":
                    out, labels = redact_pii(out)
                    findings.append(GuardrailFinding("pii", Action.REDACT,
                                                     "Personal or secret data was redacted before processing.",
                                                     labels))
                else:
                    findings.append(GuardrailFinding("pii", Action.FLAG,
                                                     "Personal or secret data detected.", labels))

        return GuardrailResult(allowed=True, text=out, findings=findings)

    def check_output(self, answer: str, *, known_sources: set[str] | None = None,
                     client_key: str = "anonymous", tokens_used: int = 0) -> GuardrailResult:
        findings: list[GuardrailFinding] = []
        out = answer

        # Outbound PII redaction is unconditional: never leak, whatever the inbound action.
        out, labels = redact_pii(out)
        if labels:
            findings.append(GuardrailFinding("pii_egress", Action.REDACT,
                                             "Personal or secret data removed from the answer.", labels))

        if (
            self.s.get("guardrails.grounding.enabled", True)
            and self.s.get("guardrails.grounding.require_citations", True)
            and (f := check_grounding(
                out,
                min_citations=int(self.s.get("guardrails.grounding.min_citations", 1)),
                known_sources=known_sources,
            ))
        ):
            findings.append(f)

        if (
            tokens_used
            and self.s.get("guardrails.rate_limit.enabled", True)
            and (f := self.limiter.add_tokens(client_key, tokens_used))
        ):
            findings.append(f)

        allowed = not any(f.action is Action.BLOCK for f in findings)
        return GuardrailResult(allowed=allowed, text=out, findings=findings)
