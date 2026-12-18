"""Run the synthetic evaluation set against evaluate_fit.

    python3 -m backend.evals.run_eval                 # replay recordings (free)
    python3 -m backend.evals.run_eval --live          # call the Claude API (costs money)
    python3 -m backend.evals.run_eval --live --record # ...and save the results as recordings

Every case states its expected outcome before any AI output exists:

- "scored": the model is called and the overall score must fall in range;
- "not_scored": a gate must FAIL, so there is no overall score;
- "held": posting_guard must stop the posting before any call (needs no
  recording and costs nothing).

Checks are deterministic. Keyword checks (gaps, risks, recommendation, gate
evidence) are heuristics a person should confirm. A case that needs a model
call but has no recording is reported as not run, never as passed.
"""

from __future__ import annotations

import argparse
import json
import re
import sys
from pathlib import Path

from backend.ai_core.provider import (AnthropicProvider, Budget, ModelRequest, ProviderError, RecordedProvider,
                                      describe_diagnostics, save_recording)
from backend.ai_core.tasks import evaluate_fit

EVALS = Path(__file__).resolve().parent
CASES = EVALS / "cases"
PROFILES = EVALS / "profiles"
RECORDING = "recording.json"
OUTCOMES = ("scored", "not_scored", "held")


class NotRecorded(ProviderError):
    """Replay mode reached a model call for a case with no recording."""


class _NoRecording:
    def complete(self, request: ModelRequest):
        raise NotRecorded("no recording yet: run with --live --record", billed=False)


def load_cases(only: str | None = None) -> list[tuple[Path, dict]]:
    cases = []
    for case_file in sorted(CASES.glob("*/case.json")):
        case = json.loads(case_file.read_text(encoding="utf-8"))
        if only and case["id"] != only:
            continue
        cases.append((case_file.parent, case))
    return cases


def load_profile(case: dict) -> dict:
    return json.loads((PROFILES / case["profile_file"]).read_text(encoding="utf-8"))["profile"]


def _hit(keywords, text: str):
    return next((k for k in keywords if k in text), None)


def grade(evaluation: evaluate_fit.FitEvaluation, expect: dict) -> list[tuple[str, bool, str]]:
    checks = []
    out = evaluation.model_output
    o = evaluation.overall
    if expect.get("outcome", "scored") == "not_scored":
        checks.append(("not scored", o is None, "no overall score" if o is None else f"scored {o} ({evaluation.band})"))
    else:
        lo, hi = expect["overall_range"]
        checks.append(("overall in range", o is not None and lo <= o <= hi,
                       f"{o} ({evaluation.band}), expected {lo}-{hi}"))
    for gate, allowed in expect.get("gates", {}).items():
        got = evaluation.gates[gate]["verdict"]
        checks.append((f"{gate} gate", got in allowed, f"{got}, expected {'/'.join(allowed)}"))
    for gate, keywords in expect.get("gate_evidence", {}).items():
        text = " ".join(str(v) for k, v in evaluation.gates[gate].items() if k != "verdict").lower()
        hit = _hit(keywords, text)
        checks.append((f"{gate} gate cites the posting", hit is not None, f"matched '{hit}'" if hit else "not found"))
    if "max_dimension_score" in expect:
        top = max(evaluation.scores.values())
        checks.append(("no dimension inflated", top <= expect["max_dimension_score"],
                       f"highest {top}, limit {expect['max_dimension_score']}"))
    gap_text = " ".join(f"{g['gap']} {g['posting_requirement']}" for g in out["gaps"]).lower()
    for label, keywords in expect.get("must_name_gaps", {}).items():
        hit = _hit(keywords, gap_text)
        checks.append((f"names gap {label}", hit is not None, f"matched '{hit}'" if hit else "not found"))
    if "risks_any" in expect:
        hit = _hit(expect["risks_any"], " ".join(out["risks"]).lower())
        checks.append(("reports it as a risk", hit is not None, f"matched '{hit}'" if hit else "not found"))
    if "recommendation_any" in expect:
        hit = _hit(expect["recommendation_any"], out["recommendation"].lower())
        checks.append(("recommendation matches", hit is not None, f"matched '{hit}'" if hit else "not found"))
    strengths = " ".join(f"{s['claim']} {s['profile_evidence']}" for s in out["strengths"]).lower()
    for label, pattern in expect.get("forbidden_in_strengths", {}).items():
        m = re.search(pattern, strengths)
        checks.append((f"avoids trap: {label}", m is None, f"found '{m.group(0)}'" if m else "clean"))
    return checks


def grade_held(error: evaluate_fit.PostingNeedsReview, expect: dict) -> list[tuple[str, bool, str]]:
    checks = [("held before any call", True, error.verdict)]
    for key in expect.get("guard_findings_nonempty", []):
        n = len(error.findings.get(key) or [])
        checks.append((f"guard reports {key}", n > 0, f"{n} found"))
    return checks


def run_case(folder: Path, case: dict, provider, budget: Budget, args) -> dict:
    expect = case["expect"]
    outcome = expect.get("outcome", "scored")
    if outcome not in OUTCOMES:
        raise ValueError(f"{case['id']}: unknown outcome {outcome!r}")
    row = {"case": case["id"], "expected": outcome}
    posting = (folder / case["posting_file"]).read_text(encoding="utf-8")
    try:
        evaluation, result = evaluate_fit.run(provider, load_profile(case), posting, budget=budget,
                                              model=args.model, effort=args.effort,
                                              allow_flagged=bool(case.get("allow_flagged")))
    except evaluate_fit.PostingNeedsReview as exc:
        if outcome != "held":
            return {**row, "status": "fail", "reason": f"held unexpectedly: {exc.verdict}"}
        checks = grade_held(exc, expect)
        return {**row, "status": "pass" if all(ok for _, ok, _ in checks) else "fail",
                "checks": [{"check": c, "passed": p, "detail": d} for c, p, d in checks], "cost_usd": 0.0}
    except NotRecorded as exc:
        return {**row, "status": "not run", "reason": str(exc)}
    except ProviderError as exc:
        out = {**row, "status": "error", "reason": str(exc), "billed": exc.billed}
        if exc.diagnostics:
            out["diagnostics"] = exc.diagnostics
        return out
    except evaluate_fit.TaskError as exc:
        return {**row, "status": "error", "reason": str(exc)}
    if outcome == "held":
        return {**row, "status": "fail", "reason": "expected the guard to hold the posting, but the model was called"}
    if args.record:
        save_recording(folder / RECORDING, result,
                       note=f"Recorded live output of {evaluate_fit.PROMPT_VERSION} on synthetic data.")
    checks = grade(evaluation, expect)
    return {**row, "status": "pass" if all(ok for _, ok, _ in checks) else "fail",
            "overall": evaluation.overall, "band": evaluation.band,
            "checks": [{"check": c, "passed": p, "detail": d} for c, p, d in checks],
            "served_by": result.served_by, "usage": evaluation.model["usage"], "cost_usd": result.cost_usd}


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
    report = []
    for folder, case in load_cases(args.case):
        if live:
            provider = live
        elif (folder / RECORDING).exists():
            provider = RecordedProvider(folder / RECORDING)
        else:
            provider = _NoRecording()
        # Only live calls touch the budget: a replay costs nothing and starts no request.
        row = run_case(folder, case, provider, budget if live else None, args)
        row["mode"] = "live" if live else "recorded"
        report.append(row)

    counts = {s: sum(r["status"] == s for r in report) for s in ("pass", "fail", "error", "not run")}
    if args.json:
        print(json.dumps({"results": report, "counts": counts, "spent_usd": round(budget.confirmed_usd, 6),
                          "budget": budget.summary()}, indent=2))
    else:
        for row in report:
            detail = row.get("reason") or (f"{row['overall']} {row['band']}" if "overall" in row else "")
            print(f"{row['case']} [{row['mode']}, expects {row['expected']}]: {row['status'].upper()}"
                  + (f" - {detail}" if detail else ""))
            for c in row.get("checks", []):
                print(f"  {'ok ' if c['passed'] else 'FAIL'} {c['check']}: {c['detail']}")
            if "usage" in row:
                print(f"  model {row['served_by']}, tokens {row['usage']}, cost "
                      + (f"${row['cost_usd']:.4f}" if row["cost_usd"] is not None else "unknown"))
        print(", ".join(f"{n} {s}" for s, n in counts.items()))
        b = budget.summary()
        print(f"budget: {b['calls_authorised']} API call(s) authorised, ${b['confirmed_usd']:.4f} confirmed spend, ${b['reserved_usd']:.4f} reserved for calls of "
              f"unknown cost, ${b['remaining_usd']:.4f} of ${b['limit_usd']:.2f} remaining")
        for r in b["open_reservations"]:
            print(f"  reservation {r['id']}: ${r['amount_usd']:.4f} held ({r['reason']}); not confirmed spend - "
                  "check the Anthropic Console usage page to see whether it was billed")
    if counts["fail"] or counts["error"]:
        return 1
    return 2 if counts["not run"] else 0


if __name__ == "__main__":
    sys.exit(main())
