"""Adapter contract tests against the echo handler (offline, no LLM)."""

import json

import httpx
import pytest

from shared.adapter import create_adapter_app
from tests.echo_handler import EchoHandler


@pytest.fixture
async def client_and_app(test_config):
    app = create_adapter_app(EchoHandler(), test_config)
    async with app.router.lifespan_context(app):
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
            yield client, app


def _log_lines(app) -> list[dict]:
    logger = app.state.logger
    logger.flush()
    if not logger.path.exists():  # lazily created on first written line
        return []
    return [json.loads(line) for line in logger.path.read_text().splitlines()]


def _events(lines: list[dict]) -> list[str]:
    return [line["event"] for line in lines]


async def test_streaming_chunk_framing(client_and_app):
    client, app = client_and_app
    async with client.stream(
        "POST",
        "/v1/chat/completions",
        json={"messages": [{"role": "user", "content": "hello there"}], "stream": True},
    ) as response:
        assert response.status_code == 200
        assert response.headers["content-type"].startswith("text/event-stream")
        frames = [line async for line in response.aiter_lines() if line.startswith("data: ")]
    assert frames[-1] == "data: [DONE]"
    payloads = [json.loads(frame[6:]) for frame in frames[:-1]]
    assert payloads[0]["choices"][0]["delta"].get("role") == "assistant"
    content = "".join(p["choices"][0]["delta"].get("content", "") for p in payloads)
    assert content.strip() == "hello there"
    assert payloads[-1]["choices"][0]["finish_reason"] == "stop"
    assert all(p["object"] == "chat.completion.chunk" for p in payloads)


async def test_non_streaming_aggregation(client_and_app):
    client, _ = client_and_app
    response = await client.post(
        "/v1/chat/completions",
        json={"messages": [{"role": "user", "content": "ping pong"}]},
    )
    body = response.json()
    assert body["object"] == "chat.completion"
    assert body["choices"][0]["message"]["content"].strip() == "ping pong"
    assert body["choices"][0]["finish_reason"] == "stop"


async def test_transport_events_logged(client_and_app):
    client, app = client_and_app
    await client.post(
        "/v1/chat/completions",
        json={"messages": [{"role": "user", "content": "hi"}]},
        headers={"X-Session-Id": "sess-a", "X-Run-Type": "uat"},
    )
    lines = _log_lines(app)
    events = _events(lines)
    assert events[:2] == ["session_start", "turn_start"]
    assert "first_token" in events and "turn_end" in events
    assert "state_transition" in events  # emitted by handler via log_event binding
    first_token = next(line for line in lines if line["event"] == "first_token")
    assert first_token["payload"]["ttft_ms"] >= 0
    assert first_token["payload"]["degenerate"] is False
    assert all(line["run_type"] == "uat" for line in lines)
    assert all(line["session_id"] == "sess-a" for line in lines)


async def test_session_header_reuse_increments_turns(client_and_app):
    client, app = client_and_app
    for text in ("one", "two"):
        await client.post(
            "/v1/chat/completions",
            json={"messages": [{"role": "user", "content": text}]},
            headers={"X-Session-Id": "sess-b"},
        )
    lines = [line for line in _log_lines(app) if line["event"] == "turn_start"]
    assert [line["turn_id"] for line in lines] == ["t-0001", "t-0002"]
    assert _events(_log_lines(app)).count("session_start") == 1


async def test_prefix_hash_continuation_without_header(client_and_app):
    client, app = client_and_app
    first = await client.post(
        "/v1/chat/completions",
        json={"messages": [{"role": "user", "content": "alpha beta"}]},
    )
    reply = first.json()["choices"][0]["message"]["content"]
    await client.post(
        "/v1/chat/completions",
        json={
            "messages": [
                {"role": "user", "content": "alpha beta"},
                {"role": "assistant", "content": reply},
                {"role": "user", "content": "gamma"},
            ]
        },
    )
    lines = _log_lines(app)
    session_ids = {line["session_id"] for line in lines}
    assert len(session_ids) == 1  # both turns attributed to the same session
    turn_ids = [line["turn_id"] for line in lines if line["event"] == "turn_start"]
    assert turn_ids == ["t-0001", "t-0002"]


async def test_outcome_logged_on_turndone(client_and_app):
    client, app = client_and_app
    await client.post(
        "/v1/chat/completions",
        json={"messages": [{"role": "user", "content": "ok bye"}]},
        headers={"X-Session-Id": "sess-c"},
    )
    lines = _log_lines(app)
    outcome = next(line for line in lines if line["event"] == "outcome")
    assert outcome["payload"]["outcome"] == "completed"


async def test_openwebui_task_requests_not_logged(client_and_app):
    client, app = client_and_app
    response = await client.post(
        "/v1/chat/completions",
        json={"messages": [{"role": "user", "content": "generate a title"}]},
        headers={"X-OpenWebUI-Task": "title"},
    )
    assert response.json()["choices"][0]["message"]["content"] == "OK"
    assert _log_lines(app) == []


async def test_models_and_health(client_and_app):
    client, _ = client_and_app
    models = (await client.get("/v1/models")).json()
    assert models["data"][0]["id"] == "riley-pydantic-ai"
    health = (await client.get("/health")).json()
    assert health["runtime"] == "embedded"
    assert health["prompt_version"] == "1.0"


async def test_interrupted_stream_still_logs_turn_end(test_config):
    """A client disconnect mid-stream must still produce a turn_end line."""
    import time
    from contextlib import aclosing

    from shared.adapter import TurnRequest, _Session

    app = create_adapter_app(EchoHandler(), test_config)
    async with app.router.lifespan_context(app):
        logger = app.state.logger
        session = _Session(session_id="sess-x", debtor_id="D-001", run_type="manual")
        request = TurnRequest(
            session_id="sess-x",
            turn_id="t-0001",
            user_text="a b c d e f g h",
            messages=[{"role": "user", "content": "a b c d e f g h"}],
            is_new_session=True,
            debtor_id="D-001",
            stream=True,
        )
        consumed = 0
        async with aclosing(
            app.state.run_turn(logger, session, request, time.monotonic())
        ) as items:
            async for _ in items:
                consumed += 1
                if consumed >= 2:
                    break  # aclosing() closes the generator — simulates a disconnect
        logger.flush()
        lines = [json.loads(line) for line in logger.path.read_text().splitlines()]
        turn_end = next(line for line in lines if line["event"] == "turn_end")
        assert turn_end["payload"]["interrupted"] is True


async def test_malformed_requests_get_400(client_and_app):
    client, _ = client_and_app
    r = await client.post(
        "/v1/chat/completions", content=b"{not json", headers={"Content-Type": "application/json"}
    )
    assert r.status_code == 400
    r = await client.post("/v1/chat/completions", json={"messages": []})
    assert r.status_code == 400
    r = await client.post("/v1/chat/completions", json={"stream": True})
    assert r.status_code == 400
    r = await client.post(
        "/v1/chat/completions", json={"messages": [{"role": "system", "content": "x"}]}
    )
    assert r.status_code == 400  # no user message


async def test_streaming_turns_serialized_per_session(test_config):
    """Two concurrent streams on one session must never run handler turns concurrently."""
    import asyncio

    class CountingHandler(EchoHandler):
        active = 0
        max_active = 0

        async def handle_turn(self, request):
            CountingHandler.active += 1
            CountingHandler.max_active = max(CountingHandler.max_active, CountingHandler.active)
            try:
                await asyncio.sleep(0.05)
                yield "word "
                await asyncio.sleep(0.05)
                yield "word"
            finally:
                CountingHandler.active -= 1

    app = create_adapter_app(CountingHandler(), test_config)
    async with app.router.lifespan_context(app):
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://t") as client:

            async def one_stream(text: str):
                async with client.stream(
                    "POST",
                    "/v1/chat/completions",
                    json={"messages": [{"role": "user", "content": text}], "stream": True},
                    headers={"X-Session-Id": "same-session"},
                ) as response:
                    async for _ in response.aiter_lines():
                        pass

            await asyncio.gather(one_stream("first"), one_stream("second"))
    assert CountingHandler.max_active == 1
