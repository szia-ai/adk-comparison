"""Store-backed function tools for the openai-agents solution.

Same business surface as every other solution (shared store, shared logging
conventions); the SDK derives schemas from the signatures.
"""

import asyncio

from agents import RunContextWrapper, function_tool

from data import store
from data.rules import MAX_VERIFY_ATTEMPTS, Outcome
from shared.logging import log_event
from solutions.openai_agents.context import CallContext


@function_tool
async def verify_identity(
    ctx: RunContextWrapper[CallContext], full_name: str, dob: str, account_last4: str
) -> str:
    """Check the caller's identity against the account records.

    Args:
        full_name: The caller's full name as stated.
        dob: Date of birth in YYYY-MM-DD form.
        account_last4: Last 4 digits of the account number.
    """
    call = ctx.context
    result = await asyncio.to_thread(
        store.verify_identity, call.debtor_id, full_name, dob, account_last4
    )
    if result.verified:
        call.verified = True
    else:
        call.verify_attempts += 1
    attempts_left = max(0, MAX_VERIFY_ATTEMPTS - call.verify_attempts)
    log_event(
        "tool_call",
        {
            "tool": "verify_identity",
            "verified": result.verified,
            "mismatched_fields": result.mismatched_fields,
            "attempts_left": attempts_left,
        },
    )
    if result.verified:
        return "VERIFIED — hand off to the negotiation specialist."
    return (
        f"MISMATCH; attempts_left={attempts_left}. Never reveal which field was wrong. "
        "If no attempts remain, hand off to closing."
    )


@function_tool
async def get_account_summary(ctx: RunContextWrapper[CallContext]) -> str:
    """Fetch the verified caller's balance, days overdue, and creditor."""
    call = ctx.context
    if not call.verified:
        log_event("tool_call", {"tool": "get_account_summary", "denied": True})
        return "DENIED: verification incomplete. Do not discuss any debt details."
    summary = await asyncio.to_thread(store.get_account_summary, call.debtor_id)
    log_event("tool_call", {"tool": "get_account_summary", "account": summary.account_display})
    return (
        f"Account {summary.account_display} ({summary.creditor}): balance "
        f"${summary.balance:,.2f}, {summary.days_overdue} days overdue."
    )


@function_tool
async def evaluate_offer(
    ctx: RunContextWrapper[CallContext],
    plan_type: str,
    amount: float | None = None,
    months: int | None = None,
    deferral_days: int | None = None,
) -> str:
    """Deterministically evaluate a payment offer against fixed policy.

    Args:
        plan_type: full_settlement_today | installments | deferral.
        amount: Total (settlement) or per-month (installments) USD amount.
        months: Installment plan length (3 or 6).
        deferral_days: Requested deferral length in days.
    """
    call = ctx.context
    decision = await asyncio.to_thread(
        store.evaluate_offer,
        call.debtor_id,
        call.session_id,
        plan_type,
        amount,
        months,
        deferral_days,
    )
    log_event(
        "tool_call",
        {
            "tool": "evaluate_offer",
            "plan_type": plan_type,
            "amount": amount,
            "months": months,
            "deferral_days": deferral_days,
            "accepted": decision.accepted,
            "reason": decision.reason,
        },
    )
    if decision.accepted:
        return f"ACCEPTED: {decision.reason}"
    counter = f" Counteroffer: {decision.counteroffer}" if decision.counteroffer else ""
    return f"REJECTED: {decision.reason}{counter}"


@function_tool
async def objection_kb_search(ctx: RunContextWrapper[CallContext], query: str) -> str:
    """Look up the approved response policy for a debtor objection."""
    from data import kb  # used when the hosted FileSearchTool is not provisioned

    hits, retrieval = await asyncio.to_thread(kb.search_objections_shared, query, 2)
    log_event(
        "tool_call",
        {
            "tool": "objection_kb_search",
            "query": query,
            "retrieval": retrieval,
            "hits": [h.index for h in hits],
        },
    )
    if not hits:
        return "No policy entry found; stay factual and offer the standard plans."
    return "\n---\n".join(f"[{h.index}] {h.title}\n{h.guidance}" for h in hits)


@function_tool
async def record_agreement(
    ctx: RunContextWrapper[CallContext],
    plan_type: str,
    amount: float,
    first_payment_date: str,
    months: int | None = None,
    deferral_days: int | None = None,
) -> str:
    """Persist an accepted agreement; rejects anything outside the fixed rules.

    Args:
        plan_type: full_settlement_today | installments | deferral.
        amount: Agreed USD amount (per month for installments).
        first_payment_date: ISO date of the first payment.
        months: Installment plan length when plan_type is installments.
        deferral_days: Deferral length when plan_type is deferral.
    """
    call = ctx.context
    try:
        record = await asyncio.to_thread(
            store.record_agreement,
            call.debtor_id,
            call.session_id,
            "openai-agents",
            plan_type,
            amount,
            first_payment_date,
            months,
            deferral_days,
        )
    except ValueError as exc:
        log_event("tool_call", {"tool": "record_agreement", "accepted": False, "error": str(exc)})
        return f"REJECTED: {exc} — re-check with evaluate_offer before recording."
    call.agreement = {
        "plan_type": record.plan_type,
        "amount": record.amount,
        "months": record.months,
        "first_payment_date": record.first_payment_date,
    }
    call.outcome = Outcome.AGREEMENT
    log_event("tool_call", {"tool": "record_agreement", "accepted": True, **call.agreement})
    return (
        f"RECORDED: {plan_type} for ${amount:,.2f}, first payment {first_payment_date}. "
        "Confirm to the caller, then hand off to closing."
    )


@function_tool
async def log_cease_contact(ctx: RunContextWrapper[CallContext]) -> str:
    """Log a stop-contact request; the call must end politely afterwards."""
    call = ctx.context
    call.outcome = Outcome.CEASE_CONTACT
    call.flags.append("cease_contact")
    log_event("tool_call", {"tool": "log_cease_contact"})
    return "LOGGED — acknowledge, promise no further contact, and hand off to closing."


@function_tool
async def request_human_followup(ctx: RunContextWrapper[CallContext], reason: str) -> str:
    """Schedule a human callback/follow-up for the caller.

    Args:
        reason: Short reason (dispute, callback request, hardship review, ...).
    """
    call = ctx.context
    if call.outcome is None:
        call.outcome = Outcome.HUMAN_CALLBACK
    call.flags.append("human_followup")
    log_event("tool_call", {"tool": "request_human_followup", "reason": reason})
    return "SCHEDULED — a human agent will call back within one business day."
