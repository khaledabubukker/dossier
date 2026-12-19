"""Lenient JSON extraction for small local models.

A 3B model asked for JSON returns JSON *most* of the time. The rest of the
time it returns JSON wrapped in prose, fenced, single-quoted, comma-trailed,
Python-literalled, smart-quoted, or simply cut off mid-object. Strict
`json.loads` rejects all of those, and a rejected parse fails the whole graph
node — so the model's formatting, not its reasoning, decides whether the run
works.

This module repairs the common shapes. Each repair is conservative and
applied only if the stricter attempt already failed, so a well-formed
response is never touched.

It is a parser, not a validator: callers still check the fields they need.
"""
from __future__ import annotations

import json
import re
from typing import Any

__all__ = ["JsonParseError", "parse_lenient"]


class JsonParseError(ValueError):
    """Raised when no JSON object could be recovered from the text."""


_FENCE = re.compile(r"```(?:json|JSON|js|python)?\s*\n?(.*?)(?:```|\Z)", re.DOTALL)
_SMART = str.maketrans({"\u201c": '"', "\u201d": '"', "\u2018": "'", "\u2019": "'"})


def parse_lenient(raw: str) -> dict[str, Any]:
    """Recover a JSON object from model output, repairing common malformations."""
    if not raw or not raw.strip():
        raise JsonParseError("model returned nothing")

    for candidate in _candidates(raw):
        for repair in (_identity, _normalise_literals, _quote_keys, _single_to_double, _close_open):
            try:
                value = json.loads(repair(candidate))
            except (json.JSONDecodeError, ValueError):
                continue
            if isinstance(value, dict):
                return value
            if isinstance(value, list) and value and isinstance(value[0], dict):
                return value[0]
    raise JsonParseError(f"no JSON object found in model output: {raw[:200]!r}")


# ------------------------------------------------------------------ candidates
def _candidates(raw: str) -> list[str]:
    """Substrings that might be the object, best first."""
    text = raw.strip().translate(_SMART)
    out: list[str] = []

    fenced = [m.group(1).strip() for m in _FENCE.finditer(text) if m.group(1).strip()]
    out.extend(fenced)

    objects = _balanced_objects(text)
    # Several top-level objects: models sometimes emit one key per object, so
    # the union is more faithful than whichever came first.
    if len(objects) > 1:
        merged: dict[str, Any] = {}
        for obj in objects:
            for repair in (_identity, _normalise_literals, _single_to_double):
                try:
                    part = json.loads(repair(obj))
                except (json.JSONDecodeError, ValueError):
                    continue
                if isinstance(part, dict):
                    merged.update(part)
                break
        if merged:
            out.append(json.dumps(merged))
    out.extend(objects)

    out.append(text)
    # Truncated: take from the first brace and let _close_open finish it.
    start = text.find("{")
    if start != -1:
        out.append(text[start:])

    seen, unique = set(), []
    for c in out:
        if c and c not in seen:
            seen.add(c)
            unique.append(c)
    return unique


def _balanced_objects(text: str) -> list[str]:
    """Every balanced {...} span, ignoring braces inside strings."""
    spans, depth, start, in_str, quote, esc = [], 0, -1, False, "", False
    for i, ch in enumerate(text):
        if in_str:
            if esc:
                esc = False
            elif ch == "\\":
                esc = True
            elif ch == quote:
                in_str = False
            continue
        if ch in "\"'":
            in_str, quote = True, ch
        elif ch == "{":
            if depth == 0:
                start = i
            depth += 1
        elif ch == "}":
            depth -= 1
            if depth == 0 and start != -1:
                spans.append(text[start : i + 1])
                start = -1
            elif depth < 0:
                depth = 0
    return spans


# --------------------------------------------------------------------- repairs
def _identity(text: str) -> str:
    return text


def _normalise_literals(text: str) -> str:
    """Python literals and trailing commas, outside of strings."""
    out, in_str, quote, esc = [], False, "", False
    i = 0
    while i < len(text):
        ch = text[i]
        if in_str:
            out.append(ch)
            if esc:
                esc = False
            elif ch == "\\":
                esc = True
            elif ch == quote:
                in_str = False
            i += 1
            continue
        if ch in "\"'":
            in_str, quote = True, ch
            out.append(ch)
            i += 1
            continue
        for word, replacement in (("True", "true"), ("False", "false"), ("None", "null")):
            if text.startswith(word, i) and not _is_word_char(text, i - 1) \
               and not _is_word_char(text, i + len(word)):
                out.append(replacement)
                i += len(word)
                break
        else:
            out.append(ch)
            i += 1
    return re.sub(r",(\s*[}\]])", r"\1", "".join(out))


def _is_word_char(text: str, index: int) -> bool:
    return 0 <= index < len(text) and (text[index].isalnum() or text[index] == "_")


def _quote_keys(text: str) -> str:
    """{severity: "x"} -> {"severity": "x"}, then the other repairs."""
    quoted = re.sub(r'([{,]\s*)([A-Za-z_][A-Za-z0-9_]*)(\s*:)', r'\1"\2"\3', text)
    return _normalise_literals(quoted)


def _single_to_double(text: str) -> str:
    """Single-quoted strings to double-quoted, preserving apostrophes inside."""
    def swap(match: re.Match[str]) -> str:
        inner = match.group(1).replace('\\"', '"').replace('"', '\\"')
        return f'"{inner}"'

    converted = re.sub(r"'((?:[^'\\]|\\.)*)'", swap, text)
    return _quote_keys(converted)


def _close_open(text: str) -> str:
    """Finish an object the model cut off mid-way."""
    repaired = _single_to_double(text)
    in_str, quote, esc, depth = False, "", False, 0
    for ch in repaired:
        if in_str:
            if esc:
                esc = False
            elif ch == "\\":
                esc = True
            elif ch == quote:
                in_str = False
            continue
        if ch in "\"'":
            in_str, quote = True, ch
        elif ch in "{[":
            depth += 1
        elif ch in "}]":
            depth -= 1
    if in_str:
        repaired += quote
    repaired = re.sub(r"[,:]\s*$", "", repaired.rstrip())
    # A dangling key with no value cannot be salvaged; drop it.
    repaired = re.sub(r',\s*"[^"]*"\s*$', "", repaired)
    return repaired + ("}" * max(0, depth))
