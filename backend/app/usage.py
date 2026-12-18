"""AI usage and cost per organization, with confirmed spend kept apart from holds.

One usage_records row per model call, written in two steps:

1. begin_call() before the call: the worst case is reserved and committed, so the
   monthly budget counts it even if the worker dies mid-call.
2. finish_call() after it, from the in-process Budget the AI core charged:
   - confirmed: the API reported the cost, or confirmed the call was not billed (0);
   - reserved: billing unknown (connection failure, timeout, billed with no price),
     the hold stays until a person reconciles it with the Anthropic Console.

Nothing releases a reservation except a known outcome in finish_call() or a person's
reconcile(). Monthly committed spend counts confirmed plus open reservations, so an
unknown outcome still blocks spending.
"""

from __future__ import annotations

from decimal import Decimal

from backend.ai_core.provider import Budget, ModelResult, ProviderError

MONTH = "created_at >= date_trunc('month', now())"


def month_summary(cur, monthly_limit_usd) -> dict:
    cur.execute(f"""SELECT count(*) AS calls,
                           coalesce(sum(confirmed_usd), 0) AS confirmed_usd,
                           coalesce(sum(reserved_usd) FILTER (WHERE status = 'reserved'), 0) AS reserved_usd,
                           count(*) FILTER (WHERE status = 'reserved') AS open_reservations
                    FROM usage_records WHERE org_id = app_current_org() AND {MONTH}""")
    row = cur.fetchone()
    limit = Decimal(str(monthly_limit_usd))
    committed = row["confirmed_usd"] + row["reserved_usd"]
    return {"period": "current_month", "calls": row["calls"], "monthly_limit_usd": float(limit),
            "confirmed_usd": float(row["confirmed_usd"]), "reserved_usd": float(row["reserved_usd"]),
            "open_reservations": row["open_reservations"],
            "remaining_usd": float(max(limit - committed, Decimal(0)))}


def org_monthly_limit(cur) -> Decimal:
    cur.execute("SELECT monthly_ai_budget_usd FROM organizations WHERE id = app_current_org()")
    row = cur.fetchone()
    return row["monthly_ai_budget_usd"] if row else Decimal(0)


def remaining_this_month(cur) -> float:
    return month_summary(cur, org_monthly_limit(cur))["remaining_usd"]


def begin_call(cur, *, worst_case_usd: float, evaluation_id, job_id, model: str) -> dict:
    """Reserve the worst case for a call about to start. Commit before calling."""
    cur.execute("""INSERT INTO usage_records (org_id, evaluation_id, job_id, status, model, reserved_usd, reason)
                   VALUES (app_current_org(), %s, %s, 'reserved', %s, %s, 'call in progress')
                   RETURNING id, status, reserved_usd""", (evaluation_id, job_id, model, round(worst_case_usd, 6)))
    return cur.fetchone()


def finish_call(cur, usage_id, budget: Budget, *, result: ModelResult | None = None,
                error: BaseException | None = None) -> dict:
    """Settle the hold from what the Budget recorded for this call."""
    open_holds = [r for r in budget.reservations if r.open]
    usage = result.usage if result is not None else getattr(error, "usage", None)
    model = result.served_by if result is not None else getattr(error, "model", None)
    if open_holds:
        reason = "; ".join(r.reason for r in open_holds)
        cur.execute("""UPDATE usage_records SET reserved_usd = %s, reason = %s,
                           model = coalesce(%s, model)
                       WHERE org_id = app_current_org() AND id = %s AND status = 'reserved'
                       RETURNING id, status, confirmed_usd, reserved_usd""",
                    (round(sum(r.amount_usd for r in open_holds), 6), reason[:500], model, usage_id))
        return cur.fetchone()
    if isinstance(error, ProviderError) and error.billed is False:
        reason = "not billed (rejected or never sent)"
    elif result is not None and result.recorded:
        reason = "replayed recording, no API call"
    else:
        reason = "cost reported by the API"
    cur.execute("""UPDATE usage_records SET status = 'confirmed', confirmed_usd = %s, reserved_usd = 0,
                       reason = %s, model = coalesce(%s, model), input_tokens = %s, output_tokens = %s,
                       cache_creation_tokens = %s, cache_read_tokens = %s, request_id = %s
                   WHERE org_id = app_current_org() AND id = %s AND status = 'reserved'
                   RETURNING id, status, confirmed_usd, reserved_usd""",
                (round(budget.confirmed_usd, 6), reason, model,
                 getattr(usage, "input_tokens", 0), getattr(usage, "output_tokens", 0),
                 getattr(usage, "cache_creation_tokens", 0), getattr(usage, "cache_read_tokens", 0),
                 result.request_id if result is not None else None, usage_id))
    return cur.fetchone()


def reconcile(cur, usage_id, actual_usd: float) -> dict | None:
    """A person's figure from the Anthropic Console replaces a hold."""
    if actual_usd < 0:
        raise ValueError("actual_usd cannot be negative")
    cur.execute("""UPDATE usage_records SET status = 'reconciled', confirmed_usd = %s, reserved_usd = 0,
                       reconciled_at = now()
                   WHERE org_id = app_current_org() AND id = %s AND status = 'reserved'
                   RETURNING id, status, confirmed_usd, reserved_usd, reconciled_at""", (actual_usd, usage_id))
    return cur.fetchone()


def list_records(cur, *, limit: int = 100) -> list[dict]:
    cur.execute("""SELECT id, evaluation_id, job_id, kind, status, model, input_tokens, output_tokens,
                          cache_creation_tokens, cache_read_tokens, confirmed_usd, reserved_usd, reason,
                          request_id, created_at, reconciled_at
                   FROM usage_records WHERE org_id = app_current_org() ORDER BY created_at DESC LIMIT %s""",
                (limit,))
    return cur.fetchall()
