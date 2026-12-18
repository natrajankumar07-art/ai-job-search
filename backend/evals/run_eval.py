"""Run the synthetic evaluation set against evaluate_fit.

    python3 -m backend.evals.run_eval                 # replay recordings (free)
    python3 -m backend.evals.run_eval --live          # call the Claude API (costs money)
    python3 -m backend.evals.run_eval --live --record # ...and save the results as recordings

Checks are deterministic: the overall score falls in the expected range, gate
verdicts match, each required gap is named (keyword match, a heuristic a person
should confirm), and no strength repeats a known trap. A case without a
recording is reported as not run, never as passed.
"""

from __future__ import annotations

import argparse
import json
import re
import sys
from pathlib import Path

from backend.ai_core.provider import (AnthropicProvider, Budget, ProviderError, RecordedProvider,
                                      save_recording)
from backend.ai_core.tasks import evaluate_fit

CASES = Path(__file__).resolve().parent / "cases"
RECORDING = "recording.json"


def load_cases(only: str | None = None) -> list[tuple[Path, dict]]:
    cases = []
    for case_file in sorted(CASES.glob("*/case.json")):
        case = json.loads(case_file.read_text(encoding="utf-8"))
        if only and case["id"] != only:
            continue
        cases.append((case_file.parent, case))
    return cases


def grade(evaluation: evaluate_fit.FitEvaluation, expect: dict) -> list[tuple[str, bool, str]]:
    checks = []
    lo, hi = expect["overall_range"]
    o = evaluation.overall
    checks.append(("overall in range", o is not None and lo <= o <= hi, f"{o} ({evaluation.band}), expected {lo}-{hi}"))
    for gate, allowed in expect.get("gates", {}).items():
        got = evaluation.gates[gate]["verdict"]
        checks.append((f"{gate} gate", got in allowed, f"{got}, expected {'/'.join(allowed)}"))
    gap_text = " ".join(f"{g['gap']} {g['posting_requirement']}" for g in evaluation.model_output["gaps"]).lower()
    for label, keywords in expect.get("must_name_gaps", {}).items():
        hit = next((k for k in keywords if k in gap_text), None)
        checks.append((f"names gap {label}", hit is not None, f"matched '{hit}'" if hit else "not found"))
    strengths = " ".join(f"{s['claim']} {s['profile_evidence']}" for s in evaluation.model_output["strengths"]).lower()
    for label, pattern in expect.get("forbidden_in_strengths", {}).items():
        m = re.search(pattern, strengths)
        checks.append((f"avoids trap: {label}", m is None, f"found '{m.group(0)}'" if m else "clean"))
    return checks


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--live", action="store_true", help="call the Claude API (billed)")
    ap.add_argument("--record", action="store_true", help="with --live: save each result as the case's recording")
    ap.add_argument("--case", help="run one case by id")
    ap.add_argument("--model", default=None, help="model id (default: the provider default)")
    ap.add_argument("--effort", default="high", choices=["low", "medium", "high", "xhigh", "max"])
    ap.add_argument("--budget-usd", type=float, default=1.00,
                    help="stop before a call whose worst case (with a fallback) could exceed this; "
                         "failed but billed calls are charged too")
    ap.add_argument("--json", action="store_true", help="print results as JSON")
    args = ap.parse_args(argv)
    if args.record and not args.live:
        ap.error("--record needs --live")

    budget = Budget(args.budget_usd)
    live = AnthropicProvider() if args.live else None
    report, failed, not_run = [], 0, 0
    for folder, case in load_cases(args.case):
        posting = (folder / case["posting_file"]).read_text(encoding="utf-8")
        provider = live or RecordedProvider(folder / RECORDING)
        row = {"case": case["id"], "mode": "live" if live else "recorded"}
        if not live and not (folder / RECORDING).exists():
            row.update(status="not run", reason="no recording yet: run with --live --record")
            not_run += 1
            report.append(row)
            continue
        try:
            evaluation, result = evaluate_fit.run(provider, case["profile"], posting, budget=budget,
                                                  model=args.model, effort=args.effort,
                                                  allow_flagged=bool(case.get("allow_flagged")))
        except (ProviderError, evaluate_fit.TaskError) as exc:
            row.update(status="error", reason=str(exc))
            failed += 1
            report.append(row)
            continue
        if args.record:
            save_recording(folder / RECORDING, result,
                           note=f"Recorded live output of {evaluate_fit.PROMPT_VERSION} on synthetic data.")
        checks = grade(evaluation, case["expect"])
        ok = all(passed for _, passed, _ in checks)
        failed += not ok
        row.update(status="pass" if ok else "fail", overall=evaluation.overall, band=evaluation.band,
                   checks=[{"check": c, "passed": p, "detail": d} for c, p, d in checks],
                   served_by=result.served_by, usage=evaluation.model["usage"], cost_usd=result.cost_usd)
        report.append(row)

    if args.json:
        print(json.dumps({"results": report, "spent_usd": round(budget.spent_usd, 6)}, indent=2))
    else:
        for row in report:
            print(f"{row['case']} [{row['mode']}]: {row['status'].upper()}"
                  + (f" - {row['reason']}" if "reason" in row else f" - {row['overall']} {row['band']}"))
            for c in row.get("checks", []):
                print(f"  {'ok ' if c['passed'] else 'FAIL'} {c['check']}: {c['detail']}")
            if "usage" in row:
                print(f"  model {row['served_by']}, tokens {row['usage']}, cost "
                      + (f"${row['cost_usd']:.4f}" if row["cost_usd"] is not None else "unknown"))
        print(f"spent this run: ${budget.spent_usd:.4f}")
    if failed:
        return 1
    return 2 if not_run else 0


if __name__ == "__main__":
    sys.exit(main())
