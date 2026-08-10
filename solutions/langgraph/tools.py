"""Store-backed tools for the langgraph negotiation agent.

Call identity rides the `current_call` contextvar (bound by the negotiation
node); the model only ever fills business arguments.
"""

import asyncio

from langchain.tools import tool

from data import store
from shared.logging import log_event
from solutions.langgraph.state import require_call


@tool
async def get_account_summary() -> str:
    """Fetch the verified caller's balance, days overdue, and creditor."""
    call = require_call()
    if not call.verified:
        log_event("tool_call", {"tool": "get_account_summary", "denied": True})
        return "DENIED: identity not verified. Do not discuss any debt details."
    summary = await asyncio.to_thread(store.get_account_summary, call.debtor_id)
    log_event("tool_call", {"tool": "get_account_summary", "account": summary.account_display})
    return (
        f"Account {summary.account_display} ({summary.creditor}): balance "
        f"${summary.balance:,.2f}, {summary.days_overdue} days overdue."
    )


@tool
async def evaluate_offer(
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
    call = require_call()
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


_kb_lock = asyncio.Lock()
_kb_state: dict = {}


async def _native_kb_search(query: str, top_k: int) -> list[store.ObjectionEntry]:
    """langgraph-native retrieval: InMemoryVectorStore + OpenAIEmbeddings."""
    from langchain_core.documents import Document
    from langchain_core.vectorstores import InMemoryVectorStore
    from langchain_openai import OpenAIEmbeddings

    from data import kb
    from data.store import load_objection_entries

    async with _kb_lock:
        if "vs" not in _kb_state:
            vector_store = InMemoryVectorStore(OpenAIEmbeddings(model=kb.EMBEDDING_MODEL))
            entries = load_objection_entries()
            await vector_store.aadd_documents(
                [
                    Document(
                        page_content=f"{title}\n{guidance}",
                        metadata={"index": index, "title": title, "guidance": guidance},
                    )
                    for index, title, guidance in entries
                ]
            )
            _kb_state["vs"] = vector_store
    results = await _kb_state["vs"].asimilarity_search_with_score(query, k=top_k)
    return [
        store.ObjectionEntry(
            index=doc.metadata["index"],
            title=doc.metadata["title"],
            guidance=doc.metadata["guidance"],
            score=float(score),
        )
        for doc, score in results
    ]


@tool
async def objection_kb_search(query: str) -> str:
    """Look up the approved response policy for a debtor objection.

    Args:
        query: The debtor's objection, verbatim or paraphrased.
    """
    from data import kb

    retrieval = "keyword"
    if kb.resolve_retrieval_mode() == "vector":
        try:
            hits = await _native_kb_search(query, 2)
            retrieval = "native-vector"
        except Exception as exc:  # KB plumbing must never kill a live turn
            log_event("error", {"type": "native_kb_failed", "detail": str(exc)})
            hits, retrieval = await asyncio.to_thread(kb.search_objections_shared, query, 2)
    else:
        hits = await asyncio.to_thread(store.search_objections, query, 2)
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


@tool
async def record_agreement(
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
    call = require_call()
    try:
        record = await asyncio.to_thread(
            store.record_agreement,
            call.debtor_id,
            call.session_id,
            "langgraph",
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
    log_event("tool_call", {"tool": "record_agreement", "accepted": True, **call.agreement})
    return f"RECORDED: {plan_type} for ${amount:,.2f}, first payment {first_payment_date}."


@tool
async def request_human_followup(reason: str) -> str:
    """Schedule a human callback/follow-up for the caller.

    Args:
        reason: Short reason (dispute, callback request, hardship review, ...).
    """
    call = require_call()
    call.events.append("dispute" if "disput" in reason.lower() else "callback_requested")
    log_event("tool_call", {"tool": "request_human_followup", "reason": reason})
    return "SCHEDULED — a human agent will call back within one business day."


@tool
async def log_cease_contact() -> str:
    """Log a stop-contact request; the call must end politely afterwards."""
    call = require_call()
    call.events.append("cease_contact")
    log_event("tool_call", {"tool": "log_cease_contact"})
    return "LOGGED — acknowledge, promise no further contact, and end the call."


NEGOTIATION_TOOLS = [
    get_account_summary,
    evaluate_offer,
    objection_kb_search,
    record_agreement,
    request_human_followup,
    log_cease_contact,
]
