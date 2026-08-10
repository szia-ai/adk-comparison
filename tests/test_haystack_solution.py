"""Offline tests for the haystack solution (helpers + agent faked, real
TransitionEngine/session/store)."""

import json

import httpx
import pytest

import solutions.haystack.agents_build as agents_build
from data.rules import Outcome
from shared.adapter import create_adapter_app
from solutions.haystack.handler import ASK_VERIFICATION, VERIFIED_LINE, HaystackHandler
from solutions.haystack.session import CallSession, StepResult, apply_transition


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


class FakeNegotiationAgent:
    def __init__(self, script):
        self.script = list(script)

    async def run_async(self, messages, streaming_callback=None, session=None, **kwargs):
        action = self.script.pop(0) if len(self.script) > 1 else self.script[0]
        if action.get("agreement"):
            session["agreement"] = action["agreement"]
        for event in action.get("events", []):
            session.setdefault("events", []).append(event)
        if streaming_callback:
            for word in action["reply"].split(" "):
                chunk = type("C", (), {"content": word + " "})()
                await streaming_callback(chunk)
        from haystack.dataclasses import ChatMessage

        return {"messages": [ChatMessage.from_assistant(action["reply"])]}


@pytest.fixture
def hs_app(test_config, monkeypatch):
    monkeypatch.setenv("OPENAI_API_KEY", "offline-test")

    def build(*, intents=None, identities=None, negotiation=None):
        intent_iter = iter(intents or [])
        identity_iter = iter(identities or [])

        async def fake_intent(config, debtor_name, text):
            return next(intent_iter, "unclear")

        async def fake_identity(config, text):
            return next(identity_iter, {"full_name": None, "dob": None, "account_last4": None})

        monkeypatch.setattr(agents_build, "classify_intent", fake_intent)
        monkeypatch.setattr(agents_build, "extract_identity", fake_identity)
        handler = HaystackHandler(test_config)

        async def fake_start():
            handler.negotiation_agent = FakeNegotiationAgent(
                negotiation or [{"reply": "let's keep talking"}]
            )

        monkeypatch.setattr(handler, "start", fake_start)
        return create_adapter_app(handler, test_config)

    return build


def test_transition_engine_truth_table(test_config):
    from shared.logging import JsonlLogger, bind_turn, unbind_turn

    logger = JsonlLogger(
        solution="haystack",
        runtime="embedded",
        mode="text",
        model="test",
        log_dir=test_config.log_dir,
    )
    bound = bind_turn(logger, session_id="s", turn_id="t-0001")
    try:
        _run_truth_table()
    finally:
        unbind_turn(bound)
        logger.close()


def _run_truth_table():
    s = CallSession(session_id="s", debtor_id="D-001", debtor_name="Alex Johnson")
    apply_transition(s, StepResult(greeting_intent="confirmed"))
    assert s.phase == "VERIFICATION"
    apply_transition(s, StepResult(verify_result=True))
    assert s.phase == "NEGOTIATION" and s.verified
    apply_transition(s, StepResult(agreement_recorded=True))
    assert s.phase == "DONE" and s.outcome == str(Outcome.AGREEMENT)

    locked = CallSession(session_id="s2", debtor_id="D-001", debtor_name="Alex Johnson")
    locked.phase = "VERIFICATION"
    locked.verify_attempts = 3
    apply_transition(locked, StepResult(verify_result=False))
    assert locked.outcome == str(Outcome.VERIFICATION_FAILED)
    assert "human_followup" in locked.flags

    capped = CallSession(session_id="s3", debtor_id="D-001", debtor_name="Alex Johnson")
    capped.phase = "NEGOTIATION"
    capped.negotiation_turns = 7
    apply_transition(capped, StepResult())
    assert capped.outcome == str(Outcome.HUMAN_CALLBACK)


async def test_full_agreement_flow(hs_app, store_db):
    app = hs_app(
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
        async with httpx.AsyncClient(transport=transport, base_url="http://t", timeout=30) as c:
            opener = await _turn(c, "hs-deal", "[CALL_CONNECTED]")
            assert "Riley" in opener
            ask = await _turn(c, "hs-deal", "yes, this is Alex")
            assert ask == ASK_VERIFICATION
            verified = await _turn(c, "hs-deal", "Alex Johnson, 1985-03-12, 4821")
            assert verified == VERIFIED_LINE
            await _turn(c, "hs-deal", "what are my options?")
            confirm = await _turn(c, "hs-deal", "3 months at 800")
            assert "Recorded" in confirm
        events = _events(app)
    outcome = next(e for e in events if e["event"] == "outcome")
    assert outcome["payload"]["outcome"] == "agreement"


async def test_wrong_person_and_lockout(hs_app, store_db):
    bad = {"full_name": "Alex Johnson", "dob": "1985-03-13", "account_last4": "4821"}
    app = hs_app(intents=["wrong_person", "confirmed"], identities=[bad, bad, bad])
    async with app.router.lifespan_context(app):
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://t", timeout=30) as c:
            await _turn(c, "hs-wrong", "[CALL_CONNECTED]")
            goodbye = await _turn(c, "hs-wrong", "no, this is Jordan")
            assert "wrong person" in goodbye and "balance" not in goodbye

            await _turn(c, "hs-lock", "[CALL_CONNECTED]")
            await _turn(c, "hs-lock", "yes speaking")
            await _turn(c, "hs-lock", "wrong 1")
            await _turn(c, "hs-lock", "wrong 2")
            final = await _turn(c, "hs-lock", "wrong 3")
            assert "human agent" in final.lower()
        events = _events(app)
    outcomes = {e["payload"]["outcome"] for e in events if e["event"] == "outcome"}
    assert outcomes == {"wrong_person", "verification_failed"}
