"""Offline tests for the crewai solution (LLM helpers faked, real Flow runs)."""

import json

import httpx
import pytest

import solutions.crewai.agents_build as agents_build
from shared.adapter import create_adapter_app
from solutions.crewai.flow import ASK_VERIFICATION, VERIFIED_LINE
from solutions.crewai.handler import CrewAIHandler
from solutions.crewai.state import CURRENT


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
def crew_app(test_config, monkeypatch):
    monkeypatch.setenv("OPENAI_API_KEY", "offline-test")
    monkeypatch.setenv("CREWAI_DISABLE_TELEMETRY", "true")

    def build(*, intents=None, identities=None, negotiation=None):
        intent_iter = iter(intents or [])
        identity_iter = iter(identities or [])
        negotiation_iter = iter(negotiation or [])

        async def fake_intent(config, debtor_name, text):
            return next(intent_iter, "unclear")

        async def fake_identity(config, text):
            return next(identity_iter, {"full_name": None, "dob": None, "account_last4": None})

        async def fake_negotiation(config, transcript):
            action = next(negotiation_iter, {"reply": "let's keep talking"})
            if action.get("agreement"):
                CURRENT["call"].agreement = action["agreement"]
            if action.get("event"):
                CURRENT["call"].events.append(action["event"])
            return action["reply"]

        monkeypatch.setattr(agents_build, "classify_intent", fake_intent)
        monkeypatch.setattr(agents_build, "extract_identity", fake_identity)
        monkeypatch.setattr(agents_build, "run_negotiation_agent", fake_negotiation)
        return create_adapter_app(CrewAIHandler(test_config), test_config)

    return build


async def test_full_agreement_flow(crew_app, store_db):
    app = crew_app(
        intents=["confirmed"],
        identities=[{"full_name": "Alex Johnson", "dob": "1985-03-12", "account_last4": "4821"}],
        negotiation=[
            {"reply": "We can settle or do installments."},
            {
                "reply": "Recorded: 3 monthly payments of $800.",
                "agreement": {"plan_type": "installments", "amount": 800.0, "months": 3},
            },
        ],
    )
    async with app.router.lifespan_context(app):
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://t", timeout=60) as c:
            opener = await _turn(c, "cr-deal", "[CALL_CONNECTED]")
            assert "Riley" in opener
            ask = await _turn(c, "cr-deal", "yes, this is Alex")
            assert ask == ASK_VERIFICATION
            verified = await _turn(c, "cr-deal", "Alex Johnson, 1985-03-12, 4821")
            assert verified == VERIFIED_LINE
            await _turn(c, "cr-deal", "options?")
            confirm = await _turn(c, "cr-deal", "3 months at 800")
            assert "Recorded" in confirm
        events = _events(app)
    outcome = next(e for e in events if e["event"] == "outcome")
    assert outcome["payload"]["outcome"] == "agreement"


async def test_wrong_person_and_cease(crew_app, store_db):
    app = crew_app(intents=["wrong_person"])
    async with app.router.lifespan_context(app):
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://t", timeout=60) as c:
            await _turn(c, "cr-wrong", "[CALL_CONNECTED]")
            goodbye = await _turn(c, "cr-wrong", "no, this is Jordan")
            assert "wrong person" in goodbye and "balance" not in goodbye

            reply = await _turn(c, "cr-cease", "stop calling me")
            assert "stop contacting you" in reply
        events = _events(app)
    outcomes = {e["payload"]["outcome"] for e in events if e["event"] == "outcome"}
    assert outcomes == {"wrong_person", "cease_contact"}


async def test_three_mismatches_lock_out(crew_app, store_db):
    bad = {"full_name": "Alex Johnson", "dob": "1985-03-13", "account_last4": "4821"}
    app = crew_app(intents=["confirmed"], identities=[bad, bad, bad])
    async with app.router.lifespan_context(app):
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://t", timeout=60) as c:
            await _turn(c, "cr-lock", "[CALL_CONNECTED]")
            await _turn(c, "cr-lock", "yes")
            await _turn(c, "cr-lock", "wrong 1")
            await _turn(c, "cr-lock", "wrong 2")
            final = await _turn(c, "cr-lock", "wrong 3")
            assert "human agent" in final.lower()
        events = _events(app)
    outcome = next(e for e in events if e["event"] == "outcome")
    assert outcome["payload"]["outcome"] == "verification_failed"
