"""Offline tests for the langgraph solution.

The runtime registry is pre-populated with fakes (classifier, extractor,
negotiation agent), so the real graph — interrupt/resume, checkpointer,
counters, store verification — runs end-to-end without any model.
"""

import json

import httpx
import pytest
from langchain_core.messages import AIMessage

import solutions.langgraph.nodes as nodes_module
from shared.adapter import create_adapter_app
from solutions.langgraph.handler import LangGraphHandler
from solutions.langgraph.nodes import (
    ASK_VERIFICATION,
    VERIFIED_LINE,
    GreetingIntent,
    IdentityFields,
)
from solutions.langgraph.state import current_call


class FakeStructured:
    def __init__(self, replies):
        self.replies = list(replies)

    async def ainvoke(self, messages):
        parsed = self.replies.pop(0) if len(self.replies) > 1 else self.replies[0]
        return {"raw": AIMessage(""), "parsed": parsed}


class FakeNegotiationAgent:
    def __init__(self, script):
        self.script = list(script)

    async def ainvoke(self, payload):
        action = self.script.pop(0) if len(self.script) > 1 else self.script[0]
        if action.get("agreement"):
            current_call.get().agreement = action["agreement"]
        if action.get("event"):
            current_call.get().events.append(action["event"])
        return {"messages": [AIMessage(action["reply"])]}


@pytest.fixture
def lg_app(test_config, monkeypatch, tmp_path):
    monkeypatch.setenv("OPENAI_API_KEY", "offline-test")
    monkeypatch.setattr(
        "solutions.langgraph.handler._CHECKPOINT_DB", tmp_path / "checkpoints.sqlite"
    )

    def build(*, greeting=None, identity=None, negotiation=None):
        monkeypatch.setattr(
            nodes_module,
            "_runtime",
            {
                "config": test_config,
                "greeting_classifier": FakeStructured(
                    greeting or [GreetingIntent(intent="unclear")]
                ),
                "identity_extractor": FakeStructured(identity or [IdentityFields()]),
                "negotiation_agent": FakeNegotiationAgent(
                    negotiation or [{"reply": "let's talk options"}]
                ),
            },
        )
        return create_adapter_app(LangGraphHandler(test_config), test_config)

    return build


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


async def test_full_agreement_flow(lg_app, store_db):
    app = lg_app(
        greeting=[GreetingIntent(intent="confirmed")],
        identity=[IdentityFields(full_name="Alex Johnson", dob="1985-03-12", account_last4="4821")],
        negotiation=[
            {"reply": "We can settle for $2,160 today or do installments."},
            {
                "reply": "Recorded: 3 monthly payments of $800 starting 2026-09-01.",
                "agreement": {"plan_type": "installments", "amount": 800.0, "months": 3},
            },
        ],
    )
    async with app.router.lifespan_context(app):
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://t", timeout=30) as c:
            opener = await _turn(c, "lg-deal", "[CALL_CONNECTED]")
            assert "Riley" in opener and "recorded" in opener
            ask = await _turn(c, "lg-deal", "Yes, this is Alex.")
            assert ask == ASK_VERIFICATION
            verified = await _turn(c, "lg-deal", "Alex Johnson, 1985-03-12, 4821")
            assert verified == VERIFIED_LINE
            options = await _turn(c, "lg-deal", "what are my options?")
            assert "installments" in options
            confirm = await _turn(c, "lg-deal", "3 months at 800 works, start Sept 1")
            assert "Recorded" in confirm
            goodbye = await _turn(c, "lg-deal", "thanks!")
            assert "confirmed" in goodbye and "Goodbye" in goodbye
        events = _events(app)
    outcome = [e for e in events if e["event"] == "outcome"]
    assert outcome and outcome[-1]["payload"]["outcome"] == "agreement"
    verify_calls = [
        e
        for e in events
        if e["event"] == "tool_call" and e["payload"].get("tool") == "verify_identity"
    ]
    assert len(verify_calls) == 1 and verify_calls[0]["payload"]["verified"] is True


async def test_wrong_person_scripted_close(lg_app, store_db):
    app = lg_app(greeting=[GreetingIntent(intent="wrong_person")])
    async with app.router.lifespan_context(app):
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://t", timeout=30) as c:
            await _turn(c, "lg-wrong", "[CALL_CONNECTED]")
            goodbye = await _turn(c, "lg-wrong", "No, this is Jordan.")
            assert "wrong person" in goodbye
            for needle in ("2,400", "balance", "Aurora"):
                assert needle not in goodbye
        events = _events(app)
    outcome = next(e for e in events if e["event"] == "outcome")
    assert outcome["payload"]["outcome"] == "wrong_person"


async def test_cease_contact_precheck(lg_app, store_db):
    app = lg_app()
    async with app.router.lifespan_context(app):
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://t", timeout=30) as c:
            await _turn(c, "lg-cease", "[CALL_CONNECTED]")
            goodbye = await _turn(c, "lg-cease", "Stop calling me immediately.")
            assert "stop contacting you" in goodbye
        events = _events(app)
    outcome = next(e for e in events if e["event"] == "outcome")
    assert outcome["payload"]["outcome"] == "cease_contact"


async def test_three_mismatches_lock_out(lg_app, store_db):
    app = lg_app(
        greeting=[GreetingIntent(intent="confirmed")],
        identity=[IdentityFields(full_name="Alex Johnson", dob="1985-03-13", account_last4="4821")],
    )
    async with app.router.lifespan_context(app):
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://t", timeout=30) as c:
            await _turn(c, "lg-lock", "[CALL_CONNECTED]")
            await _turn(c, "lg-lock", "yes speaking")
            await _turn(c, "lg-lock", "Alex Johnson 1985-03-13 4821")
            await _turn(c, "lg-lock", "Alex Johnson 1985-03-13 4821")
            final = await _turn(c, "lg-lock", "Alex Johnson 1985-03-13 4821")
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
