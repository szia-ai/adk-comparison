"""Offline tests for the four platform proxies (platform APIs mocked)."""

import json

import httpx
import pytest

from shared.adapter import create_adapter_app
from solutions.dify.handler import DifyProxyHandler
from solutions.falcon.handler import FalconProxyHandler
from solutions.langflow.handler import LangflowProxyHandler
from solutions.n8n.handler import N8nProxyHandler


def _events(app):
    logger = app.state.logger
    logger.flush()
    if not logger.path.exists():
        return []
    return [json.loads(line) for line in logger.path.read_text().splitlines()]


async def _turn(client, session_id, text, stream=False):
    response = await client.post(
        "/v1/chat/completions",
        json={"messages": [{"role": "user", "content": text}], "stream": stream},
        headers={"X-Session-Id": session_id},
    )
    assert response.status_code == 200, response.text
    if stream:
        chunks = []
        for line in response.text.splitlines():
            if line.startswith("data: ") and line != "data: [DONE]":
                delta = json.loads(line[6:])["choices"][0]["delta"]
                chunks.append(delta.get("content", ""))
        return "".join(chunks)
    return response.json()["choices"][0]["message"]["content"]


def _mock_client(handler, respond):
    async def fake_start():
        handler.client = httpx.AsyncClient(transport=httpx.MockTransport(respond))

    return fake_start


@pytest.fixture(autouse=True)
def _env(monkeypatch):
    monkeypatch.setenv("OPENAI_API_KEY", "offline-test")


def _config_with(test_config, **overrides):
    from dataclasses import replace

    return replace(test_config, **overrides)


async def test_n8n_proxy_relays_reply_state_outcome(test_config, monkeypatch):
    config = _config_with(
        test_config,
        n8n_chat_webhook_url="http://mock/webhook",
        n8n_chat_auth_user=None,
        n8n_chat_auth_password=None,
    )
    handler = N8nProxyHandler(config)

    def respond(request):
        body = json.loads(request.content)
        assert body["action"] == "sendMessage" and body["sessionId"] == "n8n-1"
        return httpx.Response(
            200, json={"output": "Goodbye.", "state": "CLOSING", "outcome": "wrong_person"}
        )

    monkeypatch.setattr(handler, "start", _mock_client(handler, respond))
    app = create_adapter_app(handler, config)
    async with app.router.lifespan_context(app):
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://t") as client:
            reply = await _turn(client, "n8n-1", "no, wrong number")
            assert reply == "Goodbye."
        events = _events(app)
    kinds = {e["event"] for e in events}
    assert {"state_transition", "outcome", "first_token"} <= kinds
    first_token = next(e for e in events if e["event"] == "first_token")
    assert first_token["payload"]["degenerate"] is True  # no streaming upstream


async def test_falcon_proxy_relays(test_config, monkeypatch):
    config = _config_with(test_config, falcon_webhook_url="http://mock/hook", falcon_token="tok")
    handler = FalconProxyHandler(config)

    def respond(request):
        body = json.loads(request.content)
        assert body["debtor_id"] == config.falcon_debtor_id
        return httpx.Response(200, json={"reply": "Hello Alex?", "state": "GREETING"})

    monkeypatch.setattr(handler, "start", _mock_client(handler, respond))
    app = create_adapter_app(handler, config)
    async with app.router.lifespan_context(app):
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://t") as client:
            reply = await _turn(client, "fal-1", "[CALL_CONNECTED]")
            assert reply == "Hello Alex?"
        events = _events(app)
    assert "outcome" not in {e["event"] for e in events}  # non-terminal turn


async def test_dify_proxy_streams_and_reads_variables(test_config, monkeypatch):
    config = _config_with(test_config, dify_api_base="http://mock/v1", dify_api_key="app-x")
    handler = DifyProxyHandler(config)

    sse = (
        b'data: {"event": "message", "answer": "Under", "conversation_id": "c-9"}\n\n'
        b'data: {"event": "message", "answer": "stood."}\n\n'
        b'data: {"event": "node_finished", "data": {"node_type": "tool",'
        b' "title": "verify_identity"}}\n\n'
        b'data: {"event": "message_end", "metadata": {"usage": {"prompt_tokens": 90,'
        b' "completion_tokens": 12}}}\n\n'
    )

    def respond(request):
        if request.url.path.endswith("/chat-messages"):
            return httpx.Response(200, content=sse, headers={"content-type": "text/event-stream"})
        if "variables" in request.url.path:
            return httpx.Response(
                200,
                json={
                    "data": [
                        {"name": "current_state", "value": "CLOSING"},
                        {"name": "outcome", "value": "cease_contact"},
                    ]
                },
            )
        raise AssertionError(f"unexpected path {request.url.path}")

    monkeypatch.setattr(handler, "start", _mock_client(handler, respond))
    app = create_adapter_app(handler, config)
    async with app.router.lifespan_context(app):
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://t") as client:
            reply = await _turn(client, "dify-1", "stop calling", stream=True)
            assert reply == "Understood."
        events = _events(app)
    assert handler.conversations["dify-1"] == "c-9"
    kinds = [e["event"] for e in events]
    assert "tool_call" in kinds and "model_call" in kinds
    outcome = next(e for e in events if e["event"] == "outcome")
    assert outcome["payload"]["outcome"] == "cease_contact"
    first_token = next(e for e in events if e["event"] == "first_token")
    assert first_token["payload"]["degenerate"] is False  # real SSE


async def test_langflow_proxy_non_streaming_fallback(test_config, monkeypatch):
    config = _config_with(
        test_config,
        langflow_api_base="http://mock",
        langflow_api_key="key",
        langflow_flow_id="riley-collections",
    )
    handler = LangflowProxyHandler(config)
    payload = {
        "outputs": [{"outputs": [{"results": {"message": {"text": "Am I speaking with Alex?"}}}]}]
    }

    def respond(request):
        assert request.headers["x-api-key"] == "key"
        return httpx.Response(200, json=payload)

    async def fake_start():
        handler.client = httpx.AsyncClient(
            transport=httpx.MockTransport(respond), headers={"x-api-key": "key"}
        )

    monkeypatch.setattr(handler, "start", fake_start)
    app = create_adapter_app(handler, config)
    async with app.router.lifespan_context(app):
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://t") as client:
            reply = await _turn(client, "lf-1", "[CALL_CONNECTED]")
            assert reply == "Am I speaking with Alex?"
