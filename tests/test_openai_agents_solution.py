"""Offline tests for the openai-agents solution's deterministic layer.

The SDK run itself is monkeypatched where a model would be needed; the
prechecks/postchecks, counters, wiring, and terminal handling run for real.
"""

import json

import httpx
import pytest

from shared.adapter import create_adapter_app
from solutions.openai_agents.handler import (
    CAP_GOODBYE,
    CEASE_GOODBYE,
    LOCKOUT_LINE,
    OpenAIAgentsHandler,
)


@pytest.fixture
def handler(test_config, monkeypatch, tmp_path):
    monkeypatch.setenv("OPENAI_API_KEY", "offline-test")
    monkeypatch.setattr(
        "solutions.openai_agents.handler._SESSIONS_DB", tmp_path / "sessions.sqlite"
    )
    return OpenAIAgentsHandler(test_config)


def _events(app):
    logger = app.state.logger
    logger.flush()
    if not logger.path.exists():
        return []
    return [json.loads(line) for line in logger.path.read_text().splitlines()]


async def _turn(client, session_id, text):
    response = await client.post(
        "/v1/chat/completions",
        json={"messages": [{"role": "user", "content": text}]},
        headers={"X-Session-Id": session_id},
    )
    assert response.status_code == 200, response.text
    return response.json()["choices"][0]["message"]["content"]


async def test_agent_wiring(test_config, monkeypatch):
    monkeypatch.setenv("OPENAI_API_KEY", "offline-test")
    from solutions.openai_agents.agents_build import build_agents

    agents = build_agents(test_config)
    assert set(agents) == {"GREETING", "VERIFICATION", "NEGOTIATION", "CLOSING"}
    assert agents["GREETING"].tools == []  # nothing to leak, structurally
    verification_tools = [t.name for t in agents["VERIFICATION"].tools]
    assert verification_tools == ["verify_identity"]
    negotiation_tools = {t.name for t in agents["NEGOTIATION"].tools}
    assert {"get_account_summary", "evaluate_offer", "record_agreement"} <= negotiation_tools
    assert len(agents["VERIFICATION"].handoffs) == 2  # gated: negotiation + closing


async def test_cease_contact_precheck_no_sdk_run(handler, test_config, monkeypatch):
    async def must_not_run(*args, **kwargs):  # pragma: no cover
        raise AssertionError("SDK run must not happen on a cease-contact turn")
        yield  # make it a generator

    monkeypatch.setattr(handler, "_run_streamed", must_not_run)
    monkeypatch.setattr(handler, "start", _noop_coro)
    app = create_adapter_app(handler, test_config)
    async with app.router.lifespan_context(app):
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://t") as client:
            reply = await _turn(client, "oa-cease", "Please stop calling me")
            assert reply == CEASE_GOODBYE
        events = _events(app)
    outcome = next(e for e in events if e["event"] == "outcome")
    assert outcome["payload"]["outcome"] == "cease_contact"


async def test_negotiation_cap_closes_with_callback(handler, test_config, monkeypatch):
    async def fake_run(entry, text, *, fallback):
        yield "still haggling... "

    monkeypatch.setattr(handler, "_run_streamed", fake_run)
    monkeypatch.setattr(handler, "start", _noop_coro)
    app = create_adapter_app(handler, test_config)
    async with app.router.lifespan_context(app):
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://t") as client:
            await _turn(client, "oa-cap", "hello")  # greeting turn creates the session
            handler.sessions["oa-cap"].agent_key = "NEGOTIATION"
            for i in range(6):  # negotiation turns 1..6 are allowed
                reply = await _turn(client, "oa-cap", f"counter offer {i}")
                assert "haggling" in reply
            final = await _turn(client, "oa-cap", "one more")  # turn 7 hits the cap
            assert final == CAP_GOODBYE
        events = _events(app)
    outcome = next(e for e in events if e["event"] == "outcome")
    assert outcome["payload"]["outcome"] == "human_callback"


async def test_lockout_backstop_when_model_never_hands_off(handler, test_config, monkeypatch):
    async def fake_run(entry, text, *, fallback):
        entry.context.verify_attempts = 3  # what three failed tool checks do
        yield "That still didn't match."

    monkeypatch.setattr(handler, "_run_streamed", fake_run)
    monkeypatch.setattr(handler, "start", _noop_coro)
    app = create_adapter_app(handler, test_config)
    async with app.router.lifespan_context(app):
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://t") as client:
            handler_reply = await _turn(client, "oa-lock", "wrong details again")
            assert LOCKOUT_LINE in handler_reply
            after = await _turn(client, "oa-lock", "hello?")
            assert "already ended" in after
        events = _events(app)
    outcome = next(e for e in events if e["event"] == "outcome")
    assert outcome["payload"]["outcome"] == "verification_failed"


async def _noop_coro():
    return None
