"""HTTP tool backend for the Dify build — the shared store over REST.

Dify's Custom Tool nodes call these endpoints (server-side hard gating:
account details 401 until the conversation verified). Runs on port 8078
(`make dify-tools-api`); register via tools_api/openapi.yaml in Dify.

Verification attempts are tracked per ``conversation_ref`` (Dify's
sys.conversation_id) in process memory — restart the API to reset a demo.
"""

import asyncio
from dataclasses import dataclass, field

from fastapi import FastAPI, HTTPException
from pydantic import BaseModel

from data import store
from data.rules import MAX_VERIFY_ATTEMPTS
from shared.config import DEFAULT_DEBTOR_ID

app = FastAPI(title="riley-tools-api")


@dataclass
class _ConversationState:
    verified: bool = False
    attempts: int = 0
    debtor_id: str = DEFAULT_DEBTOR_ID
    events: list[dict] = field(default_factory=list)


SESSIONS: dict[str, _ConversationState] = {}


def _session(conversation_ref: str, debtor_id: str | None = None) -> _ConversationState:
    state = SESSIONS.setdefault(conversation_ref, _ConversationState())
    if debtor_id:
        state.debtor_id = debtor_id
    return state


class VerifyRequest(BaseModel):
    conversation_ref: str
    full_name: str
    dob: str
    account_last4: str
    debtor_id: str | None = None


class SummaryRequest(BaseModel):
    conversation_ref: str


class OfferRequest(BaseModel):
    conversation_ref: str
    plan_type: str
    amount: float | None = None
    months: int | None = None
    deferral_days: int | None = None


class AgreementRequest(OfferRequest):
    amount: float
    first_payment_date: str


class KbRequest(BaseModel):
    query: str


@app.post("/verify_identity")
async def verify_identity(request: VerifyRequest) -> dict:
    state = _session(request.conversation_ref, request.debtor_id)
    result = await asyncio.to_thread(
        store.verify_identity,
        state.debtor_id,
        request.full_name,
        request.dob,
        request.account_last4,
    )
    if result.verified:
        state.verified = True
    else:
        state.attempts += 1
    state.events.append({"tool": "verify_identity", "verified": result.verified})
    return {
        "verified": result.verified,
        "attempts_left": max(0, MAX_VERIFY_ATTEMPTS - state.attempts),
    }


@app.post("/get_account_summary")
async def get_account_summary(request: SummaryRequest) -> dict:
    state = SESSIONS.get(request.conversation_ref)
    if state is None or not state.verified:
        raise HTTPException(status_code=401, detail="identity_not_verified")
    summary = await asyncio.to_thread(store.get_account_summary, state.debtor_id)
    state.events.append({"tool": "get_account_summary"})
    return {
        "account": summary.account_display,
        "creditor": summary.creditor,
        "balance": summary.balance,
        "days_overdue": summary.days_overdue,
    }


@app.post("/evaluate_offer")
async def evaluate_offer(request: OfferRequest) -> dict:
    state = _session(request.conversation_ref)
    decision = await asyncio.to_thread(
        store.evaluate_offer,
        state.debtor_id,
        request.conversation_ref,
        request.plan_type,
        request.amount,
        request.months,
        request.deferral_days,
    )
    state.events.append({"tool": "evaluate_offer", "accepted": decision.accepted})
    return {
        "accepted": decision.accepted,
        "reason": decision.reason,
        "counteroffer": decision.counteroffer,
    }


@app.post("/record_agreement")
async def record_agreement(request: AgreementRequest) -> dict:
    state = _session(request.conversation_ref)
    if not state.verified:
        raise HTTPException(status_code=401, detail="identity_not_verified")
    try:
        record = await asyncio.to_thread(
            store.record_agreement,
            state.debtor_id,
            request.conversation_ref,
            "dify",
            request.plan_type,
            request.amount,
            request.first_payment_date,
            request.months,
            request.deferral_days,
        )
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    state.events.append({"tool": "record_agreement", "accepted": True})
    return {
        "recorded": True,
        "plan_type": record.plan_type,
        "amount": record.amount,
        "months": record.months,
        "first_payment_date": record.first_payment_date,
    }


@app.post("/objection_kb_search")
async def objection_kb_search(request: KbRequest) -> dict:
    hits = await asyncio.to_thread(store.search_objections, request.query, 2)
    return {"results": [{"title": h.title, "guidance": h.guidance} for h in hits]}


@app.get("/ledger/{conversation_ref}")
async def ledger(conversation_ref: str) -> dict:
    state = SESSIONS.get(conversation_ref)
    if state is None:
        return {"known": False}
    agreements = await asyncio.to_thread(store.list_agreements, conversation_ref)
    return {
        "known": True,
        "verified": state.verified,
        "attempts": state.attempts,
        "events": state.events,
        "agreements": [a.__dict__ for a in agreements],
    }
