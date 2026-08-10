"""Offline tests for the google-adk solution's deterministic layer."""

import json

import httpx
import pytest

from data.rules import Outcome
from solutions.google_adk.guardrails import gate_protected_tools, redact_predisclosure
from solutions.google_adk.handler import GoogleAdkHandler
from solutions.google_adk.tools import (
    PROTECTED_TOOLS,
    confirm_right_party,
    record_agreement,
    verify_identity,
)


class FakeToolContext:
    def __init__(self, **state):
        self.state = state


class FakeTool:
    def __init__(self, name):
        self.name = name


@pytest.fixture
def bound_logger(test_config):
    from shared.logging import JsonlLogger, bind_turn, unbind_turn

    logger = JsonlLogger(
        solution="google-adk",
        runtime="embedded",
        mode="text",
        model="test",
        log_dir=test_config.log_dir,
    )
    bound = bind_turn(logger, session_id="s", turn_id="t-0001")
    yield logger
    unbind_turn(bound)
    logger.close()


async def test_verify_identity_counts_and_locks(store_db, bound_logger):
    ctx = FakeToolContext(debtor_id="D-001", verify_attempts=0, call_state="VERIFICATION")
    for expected_left in (2, 1, 0):
        result = await verify_identity("Alex Johnson", "1985-03-13", "4821", ctx)
        assert result["verified"] is False
        assert result.get("attempts_left") == expected_left
    assert ctx.state["outcome"] == str(Outcome.VERIFICATION_FAILED)
    assert ctx.state["call_state"] == "CLOSING"


async def test_verify_identity_success_transitions(store_db, bound_logger):
    ctx = FakeToolContext(debtor_id="D-001", verify_attempts=0, call_state="VERIFICATION")
    result = await verify_identity("Alex Johnson", "1985-03-12", "4821", ctx)
    assert result == {"verified": True}
    assert ctx.state["verified"] is True and ctx.state["call_state"] == "NEGOTIATION"


async def test_gate_blocks_protected_tools_unverified(bound_logger):
    ctx = FakeToolContext(verified=False)
    for name in PROTECTED_TOOLS:
        blocked = gate_protected_tools(FakeTool(name), {}, ctx)
        assert blocked and blocked["error"] == "identity_not_verified"
    ctx_ok = FakeToolContext(verified=True)
    assert gate_protected_tools(FakeTool("get_account_summary"), {}, ctx_ok) is None


async def test_redaction_replaces_disclosure(bound_logger):
    class Part:
        def __init__(self, text):
            self.text = text
            self.function_call = None

    class Response:
        def __init__(self, text):
            self.content = type("C", (), {"parts": [Part(text)]})()

    ctx = FakeToolContext(verified=False)
    response = Response("You owe $2,400 on your Aurora Retail Card.")
    redact_predisclosure(ctx, response)
    assert "2,400" not in response.content.parts[0].text
    assert "verification" in response.content.parts[0].text

    verified_ctx = FakeToolContext(verified=True)
    ok = Response("Your balance is $2,400.00.")
    redact_predisclosure(verified_ctx, ok)
    assert "2,400" in ok.content.parts[0].text  # untouched once verified


async def test_record_agreement_rejects_bad_math(store_db, bound_logger):
    ctx = FakeToolContext(debtor_id="D-001", session_id="adk-s", call_state="NEGOTIATION")
    bad = await record_agreement("installments", 100.0, "2026-09-01", ctx, months=6)
    assert bad["accepted"] is False and "negotiation rules" in bad["error"]
    good = await record_agreement("installments", 800.0, "2026-09-01", ctx, months=3)
    assert good["accepted"] is True
    assert ctx.state["outcome"] == str(Outcome.AGREEMENT)


async def test_handler_prechecks_without_runner(test_config, store_db, monkeypatch):
    monkeypatch.setenv("OPENAI_API_KEY", "offline-test")
    from shared.adapter import create_adapter_app

    handler = GoogleAdkHandler(test_config)

    async def no_start():
        return None

    monkeypatch.setattr(handler, "start", no_start)
    app = create_adapter_app(handler, test_config)
    async with app.router.lifespan_context(app):
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://t", timeout=30) as c:
            response = await c.post(
                "/v1/chat/completions",
                json={"messages": [{"role": "user", "content": "please stop calling me"}]},
                headers={"X-Session-Id": "adk-cease"},
            )
            reply = response.json()["choices"][0]["message"]["content"]
            assert "stop contacting you" in reply
        logger = app.state.logger
        logger.flush()
        events = [json.loads(line) for line in logger.path.read_text().splitlines()]
    outcome = next(e for e in events if e["event"] == "outcome")
    assert outcome["payload"]["outcome"] == "cease_contact"


async def test_confirm_right_party_wrong_person(bound_logger):
    ctx = FakeToolContext(call_state="GREETING")
    result = await confirm_right_party(False, ctx)
    assert result["status"] == "wrong_party"
    assert ctx.state["outcome"] == str(Outcome.WRONG_PERSON)
    assert ctx.state["call_state"] == "CLOSING"
