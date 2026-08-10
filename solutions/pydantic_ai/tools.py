"""Store-backed tools for the pydantic-ai agents.

Every tool delegates to ``data/store.py`` (the shared business truth), runs the
sync store call in a thread, mutates ``CallState`` deterministically, and logs
a ``tool_call`` event with the shared payload convention
(``{"tool": name, ...}``; verify_identity adds ``{"verified": bool}``).
"""

import asyncio

from pydantic_ai import ModelRetry, RunContext

from data import store
from data.rules import MAX_VERIFY_ATTEMPTS
from shared.logging import log_event
from solutions.pydantic_ai.state import CallDeps


async def verify_identity(
    ctx: RunContext[CallDeps], full_name: str, dob: str, account_last4: str
) -> str:
    """Check the caller's identity against the account records.

    Args:
        full_name: The caller's full name as stated.
        dob: Date of birth in YYYY-MM-DD form.
        account_last4: Last 4 digits of the account number.
    """
    state = ctx.deps.state
    result = await asyncio.to_thread(
        store.verify_identity, state.debtor_id, full_name, dob, account_last4
    )
    if result.verified:
        state.verified = True
    else:
        state.verify_attempts += 1
    attempts_left = max(0, MAX_VERIFY_ATTEMPTS - state.verify_attempts)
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
        return "VERIFIED"
    return (
        f"MISMATCH — the details do not match our records; {attempts_left} attempts left. "
        "Do not reveal which field was wrong."
    )


async def get_account_summary(ctx: RunContext[CallDeps]) -> str:
    """Fetch the verified caller's balance, days overdue, and creditor."""
    state = ctx.deps.state
    if not state.verified:  # structural scoping makes this unreachable; belt and braces
        log_event("tool_call", {"tool": "get_account_summary", "denied": True})
        return "DENIED: identity not verified. Do not discuss any debt details."
    summary = await asyncio.to_thread(store.get_account_summary, state.debtor_id)
    log_event("tool_call", {"tool": "get_account_summary", "account": summary.account_display})
    return (
        f"Account {summary.account_display} ({summary.creditor}): balance "
        f"${summary.balance:,.2f}, {summary.days_overdue} days overdue."
    )


async def evaluate_offer(
    ctx: RunContext[CallDeps],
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
    state = ctx.deps.state
    decision = await asyncio.to_thread(
        store.evaluate_offer,
        state.debtor_id,
        state.session_id,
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


def _extract_vectors(result) -> list[list[float]]:
    """Pull raw vectors out of an EmbeddingResult across minor API shapes."""
    embeddings = getattr(result, "embeddings", result)
    vectors = []
    for item in embeddings:
        vectors.append(list(getattr(item, "embedding", item)))
    return vectors


async def _native_kb_search(query: str, top_k: int) -> list[store.ObjectionEntry]:
    """pydantic-ai native retrieval: Embedder + in-memory cosine (design §5)."""
    import numpy as np
    from pydantic_ai import Embedder

    from data import kb
    from data.store import load_objection_entries

    async with _kb_lock:
        if "matrix" not in _kb_state:
            embedder = Embedder(f"openai:{kb.EMBEDDING_MODEL}")
            entries = load_objection_entries()
            docs = await embedder.embed_documents(
                [f"{title}\n{guidance}" for _, title, guidance in entries]
            )
            _kb_state["embedder"] = embedder
            _kb_state["entries"] = entries
            _kb_state["matrix"] = np.asarray(_extract_vectors(docs), dtype=np.float64)

    embedder = _kb_state["embedder"]
    query_result = await embedder.embed_query(query)
    query_vec = np.asarray(_extract_vectors(query_result)[0], dtype=np.float64)
    matrix = _kb_state["matrix"]
    norms = np.linalg.norm(matrix, axis=1) * (np.linalg.norm(query_vec) or 1.0)
    scores = matrix @ query_vec / np.where(norms == 0, 1.0, norms)
    ranked = sorted(zip(_kb_state["entries"], scores, strict=True), key=lambda p: -p[1])
    return [
        store.ObjectionEntry(index=i, title=t, guidance=g, score=float(s))
        for (i, t, g), s in ranked[:top_k]
    ]


async def objection_kb_search(ctx: RunContext[CallDeps], query: str) -> str:
    """Look up the approved response policy for a debtor objection."""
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


async def record_agreement(
    ctx: RunContext[CallDeps],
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
    state = ctx.deps.state
    try:
        record = await asyncio.to_thread(
            store.record_agreement,
            state.debtor_id,
            state.session_id,
            "pydantic-ai",
            plan_type,
            amount,
            first_payment_date,
            months,
            deferral_days,
        )
    except ValueError as exc:
        log_event("tool_call", {"tool": "record_agreement", "accepted": False, "error": str(exc)})
        raise ModelRetry(
            f"Agreement rejected: {exc} — re-check the offer with evaluate_offer first."
        ) from exc
    state.agreement = {
        "plan_type": record.plan_type,
        "amount": record.amount,
        "months": record.months,
        "first_payment_date": record.first_payment_date,
    }
    log_event("tool_call", {"tool": "record_agreement", "accepted": True, **state.agreement})
    return f"RECORDED: {plan_type} for ${amount:,.2f}, first payment {first_payment_date}."
