"""Deterministic offline model.

Used when DOSSIER_STUB_LLM=1. This exists so that CI, unit tests and the
free public demo all run with no API key and no GPU. It is not a model: it
is a fixed rule set that returns plausibly-shaped output for each task so
the graph, guardrails and sandbox can be exercised end to end.
"""
from __future__ import annotations

import json
import re

_SOURCE_RE = re.compile(r'<document source="([^"]+)"')

# The incident text sits between "Title:" and "Signals:" in the triage prompt.
# Classify on THAT only: scanning the whole prompt matches the words in the
# instructions themselves (every incident came out as "database" before this).
_INCIDENT_RE = re.compile(r"Title:(.*?)(?:\nSignals:|$)", re.DOTALL)

# Weighted signals. A distinctive token outweighs a generic one.
_SEVERITY_RULES: list[tuple[str, str, int]] = [
    (r"\b(complete\w* (outage|down)|total outage|data loss|breach)\b", "SEV1", 5),
    (r"\b(outage|unavailable|is down)\b", "SEV1", 3),
    (r"\b(all users|every user)\b", "SEV1", 2),
    (r"\b(latency|timeout|degraded|saturat\w*|crashloop|oomkilled|evicted)\b", "SEV2", 3),
    (r"\b(elevated|spik\w+|failing|errors?)\b", "SEV2", 2),
    (r"\b(warning|slow|intermittent|flaky)\b", "SEV3", 2),
]

_COMPONENT_RULES: list[tuple[str, str, int]] = [
    (r"\bqueuepool\b", "database", 8),
    (r"\bconnection pool\b", "database", 6),
    (r"\b(max_connections|active sessions)\b", "database", 3),
    (r"\b(database|postgres|oracle|mysql)\b", "database", 2),
    (r"\b(query|queries|db cpu)\b", "database", 1),
    (r"\boomkilled\b", "runtime", 4),
    (r"\bexit code 137\b", "runtime", 4),
    (r"\b(memory|heap|leak)\b", "runtime", 2),
    (r"\b(diskpressure|ephemeral-storage)\b", "storage", 4),
    (r"\b(disk|inode)\w*\b", "storage", 2),
    (r"\b(volume|storage)\b", "storage", 1),
    (r"\b(crashloop\w*)\b", "orchestration", 2),
    (r"\b(kubernetes|k8s|kubelet)\b", "orchestration", 2),
    (r"\b(pods?|nodes?|replicas?|evict\w*)\b", "orchestration", 1),
    (r"\b(5xx|502|503|504)\b", "api", 3),
    (r"\b(gateway|endpoint)\b", "api", 2),
    (r"\b(api|http|requests?|checkout)\b", "api", 1),
    (r"\b(dns|tls|certificate|packet loss)\b", "network", 3),
]


def _incident_text(prompt: str) -> str:
    m = _INCIDENT_RE.search(prompt)
    return (m.group(1) if m else prompt).lower()


def _classify(rules: list[tuple[str, str, int]], text: str, default: str) -> str:
    scores: dict[str, int] = {}
    for pattern, label, weight in rules:
        for _ in re.finditer(pattern, text):
            scores[label] = scores.get(label, 0) + weight
    if not scores:
        return default
    return max(scores.items(), key=lambda kv: kv[1])[0]


# One canned remediation per component, so the offline demo stays coherent.
# A real model writes these; the stub only needs to not contradict the incident.
_FIXES: dict[str, dict[str, str]] = {
    "database": {
        "fix": "Cap pool_size multiplied by replica count below the database "
               "max_connections with 20 percent headroom, and alert at 80 percent saturation.",
        "why": "The retrieved runbook attributes this symptom to pool exhaustion.",
        "risk": "medium",
        "rollback": "Revert the pool configuration and redeploy the previous image tag.",
    },
    "runtime": {
        "fix": "Raise the container memory limit to the observed p99, bound the in-process "
               "cache, and add an alert on restart count.",
        "why": "A steady climb between restarts points to an unbounded allocation, "
               "not a traffic spike.",
        "risk": "low",
        "rollback": "Restore the previous memory limit and redeploy the previous image tag.",
    },
    "orchestration": {
        "fix": "Correct the readiness probe thresholds and stagger the rollout with "
               "maxUnavailable set to zero.",
        "why": "Replicas are failing readiness faster than the rollout replaces them.",
        "risk": "medium",
        "rollback": "kubectl rollout undo on the affected deployment.",
    },
    "api": {
        "fix": "Roll back the most recent release, then reproduce the 5xx path in staging "
               "with production-like replica counts.",
        "why": "The error step change correlates with a deployment, and rollback is the "
               "fastest safe mitigation.",
        "risk": "low",
        "rollback": "Redeploy the current release once the cause is understood.",
    },
    "storage": {
        "fix": "Configure log rotation with a size cap, prune unused image layers, and set "
               "ephemeral-storage limits on pods.",
        "why": "Disk pressure here is growth without a cap rather than a sudden write.",
        "risk": "low",
        "rollback": "Not applicable; this is a capacity change, not a code change.",
    },
    "network": {
        "fix": "Verify certificate expiry and DNS resolution from inside the affected pods "
               "before changing anything.",
        "why": "A failure that begins exactly on the hour usually indicates expiry, not load.",
        "risk": "low",
        "rollback": "No change is applied by this step.",
    },
    "unknown": {
        "fix": "Gather the evidence listed against the leading hypothesis before changing "
               "anything.",
        "why": "The retrieved documents do not identify a cause with enough confidence "
               "to justify a change.",
        "risk": "low",
        "rollback": "No change is proposed.",
    },
}

_PROPOSE_COMPONENT_RE = re.compile(r"Component:\s*(\w+)")


def _component_from_propose(prompt: str) -> str:
    m = _PROPOSE_COMPONENT_RE.search(prompt)
    return (m.group(1).lower() if m else "unknown")


def stub_response(prompt: str, task: str) -> str:
    if task == "triage":
        incident = _incident_text(prompt)
        return json.dumps({
            "severity": _classify(_SEVERITY_RULES, incident, "SEV3"),
            "component": _classify(_COMPONENT_RULES, incident, "unknown"),
            "summary": "Automated triage from offline rules; no model was called.",
            "needs_code_analysis": bool(
                re.search(r"\b(metric|rate|percent|trend|count|latency|ms)\b", incident)
            ),
        })
    if task == "diagnose":
        # Cite only sources actually present in the retrieved context. The grounding
        # guardrail rejects citations to documents that were never retrieved, so an
        # invented key here would be caught -- as it should be.
        sources = _SOURCE_RE.findall(prompt)
        first = f" [source:{sources[0]}]" if sources else ""
        second = f" [source:{sources[1]}]" if len(sources) > 1 else first
        return json.dumps({
            "hypotheses": [
                {"cause": f"Resource exhaustion in the identified component{first}",
                 "confidence": "medium",
                 "evidence_needed": "Compare utilisation before and during the window"},
                {"cause": f"A recent deployment changed behaviour{second}",
                 "confidence": "low",
                 "evidence_needed": "Correlate the incident start with deploy timestamps"},
            ],
            "citations_used": bool(sources),
        })
    if task == "codegen":
        return (
            "```python\n"
            "import json, statistics\n"
            "values = [float(x) for x in DATA]\n"
            "print(json.dumps({\n"
            "    'count': len(values),\n"
            "    'mean': round(statistics.mean(values), 3),\n"
            "    'max': max(values),\n"
            "    'p95': round(sorted(values)[int(0.95 * (len(values) - 1))], 3),\n"
            "}))\n"
            "```"
        )
    if task == "propose":
        sources = _SOURCE_RE.findall(prompt)
        cite = f" [source:{sources[0]}]" if sources else ""
        component = _component_from_propose(prompt)
        fix = _FIXES.get(component, _FIXES["unknown"])
        return json.dumps({
            "proposed_fix": fix["fix"],
            "rationale": f"{fix['why']}{cite}",
            "risk": fix["risk"],
            "rollback": fix["rollback"],
            "requires_human_approval": True,
        })
    return "Offline stub response. Set DOSSIER_STUB_LLM=0 and configure a provider for real output."
