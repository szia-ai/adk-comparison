"""Store-backed tools for the haystack negotiation Agent.

Haystack 3.0's signature feature: tools declare `inputs_from_state` so the
Agent injects the shared ``session`` dict — the model never sees or fills
call identity. Reads come from that injection; WRITES (agreement, terminal
events) go through the `bind_turn_session` channel below, because the Agent's
State wrapper may hand tools a copy of the dict (review finding #5).
"""

import threading
from contextvars import ContextVar

from haystack.tools import tool

from data import store
from shared.logging import log_event

_turn_session: ContextVar[dict | None] = ContextVar("riley_hs_session", default=None)
_thread_fallback: dict[str, dict | None] = {"current": None}


def bind_turn_session(session: dict):
    """Bind the handler-owned session dict for this turn's tool writes."""
    _thread_fallback["current"] = session
    return _turn_session.set(session)


def unbind_turn_session(token) -> None:
    _turn_session.reset(token)
    _thread_fallback["current"] = None


def _writable_session(injected: dict) -> dict:
    """Prefer the handler-owned dict; fall back to the injected one."""
    return _turn_session.get() or _thread_fallback["current"] or injected


@tool(inputs_from_state={"session": "session"})
def get_account_summary(session: dict) -> str:
    """Fetch the verified caller's balance, days overdue, and creditor."""
    if not session.get("verified"):
        log_event("tool_call", {"tool": "get_account_summary", "denied": True})
        return "DENIED: identity not verified. Do not discuss any debt details."
    summary = store.get_account_summary(session["debtor_id"])
    log_event("tool_call", {"tool": "get_account_summary", "account": summary.account_display})
    return (
        f"Account {summary.account_display} ({summary.creditor}): balance "
        f"${summary.balance:,.2f}, {summary.days_overdue} days overdue."
    )


@tool(inputs_from_state={"session": "session"})
def evaluate_offer(
    session: dict,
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
    decision = store.evaluate_offer(
        session["debtor_id"], session["session_id"], plan_type, amount, months, deferral_days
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


_kb_lock = threading.Lock()
_kb_state: dict = {}


def _get_kb_engine():
    """haystack-native retrieval: document store + embedders, lazy singleton."""
    with _kb_lock:
        if "retriever" not in _kb_state:
            from haystack import Document
            from haystack.components.embedders import OpenAIDocumentEmbedder, OpenAITextEmbedder
            from haystack.components.retrievers.in_memory import InMemoryEmbeddingRetriever
            from haystack.document_stores.in_memory import InMemoryDocumentStore

            from data import kb as shared_kb
            from data.store import load_objection_entries

            documents = [
                Document(
                    content=f"{title}\n{guidance}",
                    meta={"index": index, "title": title, "guidance": guidance},
                )
                for index, title, guidance in load_objection_entries()
            ]
            embedded = OpenAIDocumentEmbedder(model=shared_kb.EMBEDDING_MODEL).run(documents)
            document_store = InMemoryDocumentStore()
            document_store.write_documents(embedded["documents"])
            _kb_state["query_embedder"] = OpenAITextEmbedder(model=shared_kb.EMBEDDING_MODEL)
            _kb_state["retriever"] = InMemoryEmbeddingRetriever(
                document_store=document_store, top_k=2
            )
    return _kb_state["query_embedder"], _kb_state["retriever"]


def _native_kb_search(query: str) -> list[store.ObjectionEntry]:
    query_embedder, retriever = _get_kb_engine()
    embedding = query_embedder.run(query)["embedding"]
    documents = retriever.run(query_embedding=embedding)["documents"]
    return [
        store.ObjectionEntry(
            index=doc.meta.get("index", 0),
            title=doc.meta.get("title", ""),
            guidance=doc.meta.get("guidance", doc.content or ""),
            score=float(doc.score or 0.0),
        )
        for doc in documents
    ]


@tool
def objection_kb_search(query: str) -> str:
    """Look up the approved response policy for a debtor objection.

    Args:
        query: The debtor's objection, verbatim or paraphrased.
    """
    from data import kb

    retrieval = "keyword"
    if kb.resolve_retrieval_mode() == "vector":
        try:
            hits = _native_kb_search(query)
            retrieval = "native-vector"
        except Exception as exc:  # KB plumbing must never kill a live turn
            log_event("error", {"type": "native_kb_failed", "detail": str(exc)})
            hits, retrieval = kb.search_objections_shared(query, 2)
    else:
        hits = store.search_objections(query, 2)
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


@tool(inputs_from_state={"session": "session"})
def record_agreement(
    session: dict,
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
    try:
        record = store.record_agreement(
            session["debtor_id"],
            session["session_id"],
            "haystack",
            plan_type,
            amount,
            first_payment_date,
            months,
            deferral_days,
        )
    except ValueError as exc:
        log_event("tool_call", {"tool": "record_agreement", "accepted": False, "error": str(exc)})
        return f"REJECTED: {exc} — re-check with evaluate_offer before recording."
    target = _writable_session(session)
    target["agreement"] = {
        "plan_type": record.plan_type,
        "amount": record.amount,
        "months": record.months,
        "first_payment_date": record.first_payment_date,
    }
    log_event("tool_call", {"tool": "record_agreement", "accepted": True, **target["agreement"]})
    return f"RECORDED: {plan_type} for ${amount:,.2f}, first payment {first_payment_date}."


@tool(inputs_from_state={"session": "session"})
def request_human_followup(session: dict, reason: str) -> str:
    """Schedule a human callback/follow-up for the caller.

    Args:
        reason: Short reason (dispute, callback request, hardship review, ...).
    """
    events = _writable_session(session).setdefault("events", [])
    events.append("dispute" if "disput" in reason.lower() else "callback_requested")
    log_event("tool_call", {"tool": "request_human_followup", "reason": reason})
    return "SCHEDULED — a human agent will call back within one business day."


@tool(inputs_from_state={"session": "session"})
def log_cease_contact(session: dict) -> str:
    """Log a stop-contact request; the call must end politely afterwards."""
    _writable_session(session).setdefault("events", []).append("cease_contact")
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
