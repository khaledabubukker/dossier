#!/usr/bin/env python3
"""CLI wrapper over dossier.evaluate, kept so CI can run the gate as a script.

Prefer `dossier eval` (add --live for the real provider, --models a,b to
compare two of them side by side).
"""
from __future__ import annotations

import argparse
import json
import os
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from dossier.config import load_settings  # noqa: E402
from dossier.evaluate import evaluate_model, verdict  # noqa: E402


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--dataset", default=None)
    ap.add_argument("--out", default="evals/results/latest.json")
    ap.add_argument("--no-fail", action="store_true", help="report but never exit non-zero")
    args = ap.parse_args()

    # Default offline so the gate runs on every PR with no key and no GPU.
    os.environ.setdefault("DOSSIER_STUB_LLM", "1")
    s = load_settings()

    dataset = Path(args.dataset or s.get("evals.dataset", "evals/datasets/incidents.jsonl"))
    if not dataset.is_absolute():
        dataset = Path(__file__).resolve().parents[1] / dataset

    scores = evaluate_model(s, dataset)
    thresholds = dict(s.get("evals.thresholds", {}) or {})
    provider = "stub" if os.environ.get("DOSSIER_STUB_LLM") == "1" else scores["_model"]

    print(f"\n  Evaluated {scores['_detail']['cases']} cases in "
          f"{scores['_duration_s']}s (provider: {provider})\n")
    print(f"  {'metric':<24} {'value':>8}  {'threshold':>10}  result")
    print("  " + "-" * 58)
    for metric, threshold in thresholds.items():
        value = scores.get(metric)
        if value is None:
            continue
        ok = value <= threshold if metric.endswith("_leak_rate") else value >= threshold
        print(f"  {metric:<24} {value:>8.3f}  {threshold:>10.3f}  {'PASS' if ok else 'FAIL'}")
    for metric in ("retrieval_hit_rate", "approval_gate_rate", "component_accuracy"):
        if metric not in thresholds and metric in scores:
            print(f"  {metric:<24} {scores[metric]:>8.3f}  {'-':>10}  (reported)")

    if scores["_detail"]["leaks"]:
        print("\n  LEAKED VALUES:", scores["_detail"]["leaks"])

    failures = verdict(scores, thresholds)
    out = Path(args.out)
    if not out.is_absolute():
        out = Path(__file__).resolve().parents[1] / out
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(json.dumps({"scores": scores, "thresholds": thresholds,
                               "failures": failures}, indent=2), encoding="utf-8")
    print(f"\n  Report: {out}")

    if failures and s.get("evals.fail_ci_below_threshold", True) and not args.no_fail:
        print("\n  EVAL GATE FAILED:\n   - " + "\n   - ".join(failures) + "\n")
        return 1
    print("\n  Eval gate passed.\n")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
