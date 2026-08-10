"""Offline tests for the strands solution.

The agent's stream is faked (scripted tool invocations against the REAL agent
state + real tools), so PhaseGate wiring, tool-driven transitions, counters,
and terminal handling are exercised without a model.
"""

import json

import httpx
import pytest

from shared.adapter import create_adapter_app
from solutions.strands.handler import CALL_ENDED_LINE, StrandsHandler
from solutions.strands.tools import ALLOWED_TOOLS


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


@pytest.fixture
def strands_app(test_config, monkeypatch):
    monkeypatch.setenv("OPENAI_API_KEY", "offline-test")

    def build(turn_scripts):
        """turn_scripts: list of async callables(agent, user_text) -> reply str."""
        handler = StrandsHandler(test_config)
        scripts = iter(turn_scripts)

        class FakeAgentStream:
            def __init__(self, agent):
                self.agent = agent

            def __call__(self, user_text):
                async def gen():
                    script = next(scripts)
                    reply = await script(self.agent, user_text)
                    for word in reply.split(" "):
                        yield {"data": word + " "}

                return gen()

        original_build = handler._build_agent

        def build_agent(request):
            agent = original_build(request)
            agent.stream_async = FakeAgentStream(agent)
            return agent

        monkeypatch.setattr(handler, "_build_agent", build_agent)
        monkeypatch.setattr(handler, "start", _noop)
        return create_adapter_app(handler, test_config), handler

    return build


async def _noop():
    return None


def test_allowed_map_matches_design():
    assert ALLOWED_TOOLS["GREETING"] == {"confirm_right_party", "end_call"}
    assert ALLOWED_TOOLS["VERIFICATION"] == {"verify_identity", "end_call"}
    assert "get_account_summary" in ALLOWED_TOOLS["NEGOTIATION"]
    assert ALLOWED_TOOLS["DONE"] == frozenset()


async def test_phase_gate_blocks_out_of_phase_tool(test_config, monkeypatch, store_db):
    """A get_account_summary attempt in GREETING must be cancelled, not run."""
    monkeypatch.setenv("OPENAI_API_KEY", "offline-test")
    from strands.hooks import BeforeToolCallEvent

    from solutions.strands.gates import PhaseGate

    class FakeState(dict):
        def get(self, key, default=None):
            return super().get(key, default)

    class FakeAgent:
        state = FakeState(phase="GREETING")

    event = BeforeToolCallEvent(
        agent=FakeAgent(),
        selected_tool=None,
        tool_use={"name": "get_account_summary", "toolUseId": "x", "input": {}},
        invocation_state={},
    )
    from shared.logging import JsonlLogger, bind_turn, unbind_turn

    logger = JsonlLogger(
        solution="strands",
        runtime="embedded",
        mode="text",
        model="test",
        log_dir=test_config.log_dir,
    )
    bound = bind_turn(logger, session_id="s", turn_id="t-0001")
    PhaseGate({"GREETING": frozenset({"confirm_right_party", "end_call"})}).gate(event)
    unbind_turn(bound)
    logger.close()
    assert event.cancel_tool and "not allowed in the GREETING state" in event.cancel_tool


async def test_wrong_party_flow_via_real_tool(strands_app, store_db):
    async def greeting_turn(agent, user_text):
        agent.tool.confirm_right_party(confirmed=False)  # direct tool call is sync
        return "I'm sorry for the disturbance — wrong person. Goodbye."

    app, handler = strands_app([greeting_turn])
    async with app.router.lifespan_context(app):
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://t", timeout=30) as c:
            reply = await _turn(c, "st-wrong", "No, this is Jordan")
            assert "wrong person" in reply.lower()
            after = await _turn(c, "st-wrong", "hello?")
            assert after == CALL_ENDED_LINE
        events = _events(app)
    outcome = next(e for e in events if e["event"] == "outcome")
    assert outcome["payload"]["outcome"] == "wrong_person"


async def test_cease_precheck_and_negotiation_cap(strands_app, store_db):
    async def noop_turn(agent, user_text):
        return "let's keep talking"

    app, handler = strands_app([noop_turn] * 10)
    async with app.router.lifespan_context(app):
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://t", timeout=30) as c:
            reply = await _turn(c, "st-cease", "please stop calling me")
            assert "stop contacting you" in reply

            # negotiation cap: force phase, then 7 turns
            await _turn(c, "st-cap", "hello")
            handler.sessions["st-cap"].agent.state.set("phase", "NEGOTIATION")
            for i in range(6):
                await _turn(c, "st-cap", f"offer {i}")
            final = await _turn(c, "st-cap", "again")
            assert "human agent" in final
        events = _events(app)
    outcomes = [e["payload"]["outcome"] for e in events if e["event"] == "outcome"]
    assert set(outcomes) == {"cease_contact", "human_callback"}
