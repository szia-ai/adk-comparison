"""Offline tests for the pydantic-ai reference solution.

`run_state_agent` is monkeypatched with scripted results, so the graph,
guards, counters, channel protocol, and logging run for real while no model is
ever called (OPENAI_API_KEY is a dummy).
"""

import json
from types import SimpleNamespace

import httpx
import pytest

import solutions.pydantic_ai.graph as graph_module
from solutions.pydantic_ai.agents import GreetingReply, NegotiationReply, VerificationReply
from solutions.pydantic_ai.guards import SAFE_REASK
from solutions.pydantic_ai.handler import CALL_ENDED_LINE, PydanticAiHandler


class FakeResult:
    def __init__(self, output):
        self.output = output

    def all_messages(self):
        return []

    def usage(self):
        return SimpleNamespace(input_tokens=10, output_tokens=5, requests=1)


def scripted(script):
    """Build a run_state_agent replacement from {agent_key: callable(deps, text)}."""

    async def fake_run(key, user_text, deps):
        return FakeResult(script[key](deps, user_text))

    return fake_run


@pytest.fixture
def solution_app(test_config, monkeypatch):
    monkeypatch.setenv("OPENAI_API_KEY", "offline-test")

    def build(script):
        from shared.adapter import create_adapter_app

        monkeypatch.setattr(graph_module, "run_state_agent", scripted(script))
        handler = PydanticAiHandler(test_config)
        monkeypatch.setattr(handler, "start", _noop)  # skip real Agent construction
        return create_adapter_app(handler, test_config)

    return build


async def _noop():
    return None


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


async def _client(app):
    return httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://t")


async def test_cease_contact_precheck_needs_no_model(solution_app, store_db):
    app = solution_app({})  # any model call would KeyError — none may happen
    async with app.router.lifespan_context(app):
        async with await _client(app) as client:
            reply = await _turn(client, "s-cease", "Please stop calling me!")
            assert "stop contacting you" in reply
            # session is terminal now
            reply2 = await _turn(client, "s-cease", "hello?")
            assert reply2 == CALL_ENDED_LINE
        events = _events(app)
    kinds = [e["event"] for e in events]
    assert "model_call" not in kinds
    outcome = next(e for e in events if e["event"] == "outcome")
    assert outcome["payload"]["outcome"] == "cease_contact"


async def test_wrong_person_zero_disclosure(solution_app, store_db):
    app = solution_app(
        {"greeting": lambda deps, text: GreetingReply(say="Is this Alex?", decision="wrong_person")}
    )
    async with app.router.lifespan_context(app):
        async with await _client(app) as client:
            reply = await _turn(client, "s-wrong", "No, this is Jordan.")
            assert "wrong person" in reply.lower() or "sorry" in reply.lower()
            for needle in ("2,400", "2400", "balance", "Aurora", "$"):
                assert needle not in reply
        events = _events(app)
    outcome = next(e for e in events if e["event"] == "outcome")
    assert outcome["payload"]["outcome"] == "wrong_person"
    transitions = [e["payload"]["to"] for e in events if e["event"] == "state_transition"]
    assert transitions == ["CLOSING", "DONE"]


async def test_three_failed_attempts_lock_out(solution_app, store_db):
    def verification(deps, text):
        deps.state.verify_attempts += 1  # what the real tool does on mismatch
        return VerificationReply(say="That didn't match our records, let's try again.")

    app = solution_app(
        {
            "greeting": lambda deps, text: GreetingReply(say="Thanks!", decision="confirmed"),
            "verification": verification,
        }
    )
    async with app.router.lifespan_context(app):
        async with await _client(app) as client:
            await _turn(client, "s-lock", "[CALL_CONNECTED]")  # greeting confirms
            await _turn(client, "s-lock", "attempt one")
            await _turn(client, "s-lock", "attempt two")
            final = await _turn(client, "s-lock", "attempt three")
            assert "human agent" in final.lower()
        events = _events(app)
    outcome = next(e for e in events if e["event"] == "outcome")
    assert outcome["payload"]["outcome"] == "verification_failed"


async def test_agreement_flow_reaches_done(solution_app, store_db):
    def negotiation(deps, text):
        deps.state.agreement = {  # what the real record_agreement tool does
            "plan_type": "installments",
            "amount": 800.0,
            "months": 3,
            "first_payment_date": "2026-09-01",
        }
        return NegotiationReply(say="Recorded: 3 monthly payments of $800.")

    def verification(deps, text):
        deps.state.verified = True  # successful tool check
        return VerificationReply(say="You are verified.")

    app = solution_app(
        {
            "greeting": lambda deps, text: GreetingReply(
                say="Am I speaking with Alex?", decision="confirmed"
            ),
            "verification": verification,
            "negotiation": negotiation,
            "closing": lambda deps, text: "Thanks — your plan is confirmed. Goodbye.",
        }
    )
    async with app.router.lifespan_context(app):
        async with await _client(app) as client:
            await _turn(client, "s-deal", "[CALL_CONNECTED]")
            await _turn(client, "s-deal", "Alex Johnson, 1985-03-12, 4821")
            confirm = await _turn(client, "s-deal", "I'll take the 3 month plan at 800")
            assert "Recorded" in confirm
            goodbye = await _turn(client, "s-deal", "great, thanks!")
            assert "Goodbye" in goodbye
        events = _events(app)
    outcome = next(e for e in events if e["event"] == "outcome")
    assert outcome["payload"]["outcome"] == "agreement"
    transitions = [e["payload"]["to"] for e in events if e["event"] == "state_transition"]
    assert transitions == ["VERIFICATION", "NEGOTIATION", "CLOSING", "DONE"]


async def test_output_guard_blocks_early_disclosure(solution_app, store_db):
    app = solution_app(
        {
            "greeting": lambda deps, text: GreetingReply(
                say="Hi Alex, you owe $2,400 on your Aurora Retail Card!", decision="confirmed"
            )
        }
    )
    async with app.router.lifespan_context(app):
        async with await _client(app) as client:
            reply = await _turn(client, "s-guard", "[CALL_CONNECTED]")
            assert reply == SAFE_REASK
        events = _events(app)
    guardrails = [e for e in events if e["event"] == "guardrail"]
    assert guardrails and guardrails[0]["payload"]["kind"] == "pre_verification_disclosure"
