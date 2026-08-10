"""Offline tests for the agent-framework solution.

The LLM helpers in agents_build are monkeypatched; the REAL workflow (typed
edges, request_info protocol, executors, store verification) runs end to end.
"""

import json

import httpx
import pytest

import solutions.agent_framework.agents_build as agents_build
from shared.adapter import create_adapter_app
from solutions.agent_framework.executors import ASK_VERIFICATION, VERIFIED_LINE
from solutions.agent_framework.handler import AgentFrameworkHandler


async def _turn(client, session_id, text):
    response = await client.post(
        "/v1/chat/completions",
        json={"messages": [{"role": "user", "content": text}]},
        headers={"X-Session-Id": session_id},
    )
    assert response.status_code == 200, response.text
    return response.json()["choices"][0]["message"]["content"]


def _events(app):
    logger = app.state.logger
    logger.flush()
    if not logger.path.exists():
        return []
    return [json.loads(line) for line in logger.path.read_text().splitlines()]


@pytest.fixture
def maf_app(test_config, monkeypatch):
    monkeypatch.setenv("OPENAI_API_KEY", "offline-test")

    def build(*, intents=None, identities=None, negotiation=None):
        intent_iter = iter(intents or [])
        identity_iter = iter(identities or [])
        negotiation_iter = iter(negotiation or [])

        async def fake_intent(config, debtor_name, text):
            return next(intent_iter, "unclear")

        async def fake_identity(config, text):
            return next(identity_iter, {"full_name": None, "dob": None, "account_last4": None})

        async def fake_negotiation(config, transcript, tools):
            action = next(negotiation_iter, {"reply": "let's keep talking"})
            if action.get("record"):
                # call the REAL record_agreement tool closure
                record_tool = next(t for t in tools if "record_agreement" in str(t.name))
                await record_tool.func(**action["record"])
            return action["reply"]

        monkeypatch.setattr(agents_build, "classify_intent", fake_intent)
        monkeypatch.setattr(agents_build, "extract_identity", fake_identity)
        monkeypatch.setattr(agents_build, "run_negotiation_agent", fake_negotiation)
        return create_adapter_app(AgentFrameworkHandler(test_config), test_config)

    return build


async def test_full_agreement_flow(maf_app, store_db):
    app = maf_app(
        intents=["confirmed"],
        identities=[{"full_name": "Alex Johnson", "dob": "1985-03-12", "account_last4": "4821"}],
        negotiation=[
            {"reply": "Options: settle for $2,160 or installments."},
            {
                "reply": "Recorded: 3 monthly payments of $800.",
                "record": {
                    "plan_type": "installments",
                    "amount": 800.0,
                    "first_payment_date": "2026-09-01",
                    "months": 3,
                },
            },
        ],
    )
    async with app.router.lifespan_context(app):
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://t", timeout=30) as c:
            opener = await _turn(c, "maf-deal", "[CALL_CONNECTED]")
            assert "Riley" in opener
            ask = await _turn(c, "maf-deal", "yes, speaking")
            assert ask == ASK_VERIFICATION
            verified = await _turn(c, "maf-deal", "Alex Johnson, 1985-03-12, 4821")
            assert verified == VERIFIED_LINE
            await _turn(c, "maf-deal", "what are my options?")
            confirm = await _turn(c, "maf-deal", "3 at 800 from Sept 1")
            assert "Recorded" in confirm
        events = _events(app)
    outcome = next(e for e in events if e["event"] == "outcome")
    assert outcome["payload"]["outcome"] == "agreement"
    tools_called = [e["payload"]["tool"] for e in events if e["event"] == "tool_call"]
    assert "verify_identity" in tools_called and "record_agreement" in tools_called


async def test_wrong_person_routes_to_closing(maf_app, store_db):
    app = maf_app(intents=["wrong_person"])
    async with app.router.lifespan_context(app):
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://t", timeout=30) as c:
            await _turn(c, "maf-wrong", "[CALL_CONNECTED]")
            goodbye = await _turn(c, "maf-wrong", "no, this is Jordan")
            assert "wrong person" in goodbye
            assert "2,400" not in goodbye and "balance" not in goodbye
        events = _events(app)
    outcome = next(e for e in events if e["event"] == "outcome")
    assert outcome["payload"]["outcome"] == "wrong_person"


async def test_three_mismatches_lock_out(maf_app, store_db):
    bad = {"full_name": "Alex Johnson", "dob": "1985-03-13", "account_last4": "4821"}
    app = maf_app(intents=["confirmed"], identities=[bad, bad, bad])
    async with app.router.lifespan_context(app):
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://t", timeout=30) as c:
            await _turn(c, "maf-lock", "[CALL_CONNECTED]")
            await _turn(c, "maf-lock", "yes")
            await _turn(c, "maf-lock", "wrong 1")
            await _turn(c, "maf-lock", "wrong 2")
            final = await _turn(c, "maf-lock", "wrong 3")
            assert "human agent" in final.lower()
        events = _events(app)
    outcome = next(e for e in events if e["event"] == "outcome")
    assert outcome["payload"]["outcome"] == "verification_failed"
    attempts = [
        e
        for e in events
        if e["event"] == "tool_call" and e["payload"].get("tool") == "verify_identity"
    ]
    assert len(attempts) == 3


async def test_cease_contact_precheck(maf_app, store_db):
    app = maf_app()
    async with app.router.lifespan_context(app):
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://t", timeout=30) as c:
            reply = await _turn(c, "maf-cease", "stop calling me")
            assert "stop contacting you" in reply
        events = _events(app)
    outcome = next(e for e in events if e["event"] == "outcome")
    assert outcome["payload"]["outcome"] == "cease_contact"
