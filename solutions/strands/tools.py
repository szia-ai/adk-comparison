"""Store-backed tools for the strands solution.

Strands is a single model-driven agent; phase transitions happen ONLY inside
these tools (deterministic code), and the PhaseGate hook blocks any tool
called out of phase. `tool_context.agent.state` is the call state.
"""

import asyncio

from strands import tool
from strands.types.tools import ToolContext

from data import store
from data.rules import MAX_VERIFY_ATTEMPTS, Outcome
from shared.logging import log_event

VALID_END_REASONS = {
    "agreement",
    "human_callback",
    "human_followup",
    "wrong_person",
    "cease_contact",
    "verification_failed",
    "completed",
}


def _transition(state, to: str, reason: str) -> None:
    log_event("state_transition", {"from": state.get("phase"), "to": to, "reason": reason})
    state.set("phase", to)


@tool(context=True)
async def confirm_right_party(confirmed: bool, tool_context: ToolContext) -> dict:
    """Record whether the answerer is the account holder.

    Args:
        confirmed: True if they confirmed being the named person.
    """
    state = tool_context.agent.state
    log_event("tool_call", {"tool": "confirm_right_party", "confirmed": confirmed})
    if confirmed:
        _transition(state, "VERIFICATION", "right_party_confirmed")
        return {"status": "confirmed", "next": "verify identity"}
    state.set("outcome", str(Outcome.WRONG_PERSON))
    _transition(state, "CLOSING", "wrong_person")
    return {"status": "wrong_party", "next": "polite goodbye, zero details"}


@tool(context=True)
async def verify_identity(
    full_name: str, dob: str, account_last4: str, tool_context: ToolContext
) -> dict:
    """Check the caller's identity against the account records.

    Args:
        full_name: The caller's full name as stated.
        dob: Date of birth in YYYY-MM-DD form.
        account_last4: Last 4 digits of the account number.
    """
    state = tool_context.agent.state
    result = await asyncio.to_thread(
        store.verify_identity, state.get("debtor_id"), full_name, dob, account_last4
    )
    attempts = int(state.get("verify_attempts") or 0)
    if result.verified:
        state.set("verified", True)
        _transition(state, "NEGOTIATION", "verified")
    else:
        attempts += 1
        state.set("verify_attempts", attempts)
    attempts_left = max(0, MAX_VERIFY_ATTEMPTS - attempts)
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
        return {"verified": True}
    if attempts >= MAX_VERIFY_ATTEMPTS:
        state.set("outcome", str(Outcome.VERIFICATION_FAILED))
        state.set("human_followup", True)
        _transition(state, "CLOSING", "verify_attempts_exhausted")
        return {"verified": False, "attempts_left": 0, "next": "polite goodbye, human follow-up"}
    return {
        "verified": False,
        "attempts_left": attempts_left,
        "note": "never reveal which field mismatched",
    }


@tool(context=True)
async def get_account_summary(tool_context: ToolContext) -> dict:
    """Fetch the verified caller's balance, days overdue, and creditor."""
    state = tool_context.agent.state
    if not state.get("verified"):
        log_event("tool_call", {"tool": "get_account_summary", "denied": True})
        return {"error": "identity_not_verified"}
    summary = await asyncio.to_thread(store.get_account_summary, state.get("debtor_id"))
    log_event("tool_call", {"tool": "get_account_summary", "account": summary.account_display})
    return {
        "account": summary.account_display,
        "creditor": summary.creditor,
        "balance": summary.balance,
        "days_overdue": summary.days_overdue,
    }


@tool(context=True)
async def evaluate_offer(
    plan_type: str,
    tool_context: ToolContext,
    amount: float | None = None,
    months: int | None = None,
    deferral_days: int | None = None,
) -> dict:
    """Deterministically evaluate a payment offer against fixed policy.

    Args:
        plan_type: full_settlement_today | installments | deferral.
        amount: Total (settlement) or per-month (installments) USD amount.
        months: Installment plan length (3 or 6).
        deferral_days: Requested deferral length in days.
    """
    state = tool_context.agent.state
    decision = await asyncio.to_thread(
        store.evaluate_offer,
        state.get("debtor_id"),
        state.get("session_id"),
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
    return {
        "accepted": decision.accepted,
        "reason": decision.reason,
        "counteroffer": decision.counteroffer,
    }


@tool
async def objection_kb_search(query: str) -> list[dict]:
    """Look up the approved response policy for a debtor objection.

    Args:
        query: The debtor's objection, verbatim or paraphrased.
    """
    from data import kb  # strands has no native RAG primitive — shared engine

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
    return [{"title": h.title, "guidance": h.guidance} for h in hits]


@tool(context=True)
async def record_agreement(
    plan_type: str,
    amount: float,
    first_payment_date: str,
    tool_context: ToolContext,
    months: int | None = None,
    deferral_days: int | None = None,
) -> dict:
    """Persist an accepted agreement; rejects anything outside the fixed rules.

    Args:
        plan_type: full_settlement_today | installments | deferral.
        amount: Agreed USD amount (per month for installments).
        first_payment_date: ISO date of the first payment.
        months: Installment plan length when plan_type is installments.
        deferral_days: Deferral length when plan_type is deferral.
    """
    state = tool_context.agent.state
    try:
        record = await asyncio.to_thread(
            store.record_agreement,
            state.get("debtor_id"),
            state.get("session_id"),
            "strands",
            plan_type,
            amount,
            first_payment_date,
            months,
            deferral_days,
        )
    except ValueError as exc:
        log_event("tool_call", {"tool": "record_agreement", "accepted": False, "error": str(exc)})
        return {"accepted": False, "error": str(exc)}
    agreement = {
        "plan_type": record.plan_type,
        "amount": record.amount,
        "months": record.months,
        "first_payment_date": record.first_payment_date,
    }
    state.set("agreement", agreement)
    state.set("outcome", str(Outcome.AGREEMENT))
    _transition(state, "CLOSING", "agreement_recorded")
    log_event("tool_call", {"tool": "record_agreement", "accepted": True, **agreement})
    return {"accepted": True, **agreement}


@tool(context=True)
async def end_call(reason: str, tool_context: ToolContext) -> dict:
    """End the call with a terminal outcome.

    Args:
        reason: One of agreement, human_callback, human_followup, wrong_person,
            cease_contact, verification_failed, completed.
    """
    state = tool_context.agent.state
    if reason not in VALID_END_REASONS:
        return {"error": f"invalid reason; use one of {sorted(VALID_END_REASONS)}"}
    if state.get("outcome") is None:
        state.set("outcome", reason)
    log_event("tool_call", {"tool": "end_call", "reason": reason})
    _transition(state, "DONE", f"end_call:{reason}")
    return {"status": "call_ended", "outcome": state.get("outcome")}


ALL_TOOLS = [
    confirm_right_party,
    verify_identity,
    get_account_summary,
    evaluate_offer,
    objection_kb_search,
    record_agreement,
    end_call,
]

ALLOWED_TOOLS: dict[str, frozenset[str]] = {
    "GREETING": frozenset({"confirm_right_party", "end_call"}),
    "VERIFICATION": frozenset({"verify_identity", "end_call"}),
    "NEGOTIATION": frozenset(
        {
            "get_account_summary",
            "evaluate_offer",
            "objection_kb_search",
            "record_agreement",
            "end_call",
        }
    ),
    "CLOSING": frozenset({"end_call"}),
    "DONE": frozenset(),
}
