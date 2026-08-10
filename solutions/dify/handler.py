"""Proxy TurnHandler for the Dify platform build (runtime=proxied).

Real SSE passthrough: ``response_mode=streaming`` on the Service API.
Dify events → shared protocol: ``message`` → content deltas (honest TTFT),
``node_finished`` with a tool node → tool_call log, ``message_end`` usage →
turn payload, ``error`` → raised. Dify issues the ``conversation_id`` on the
first turn; the proxy maps session → conversation in-process (an adapter
restart forks the Dify-side conversation — logged, acceptable for the demo).
"""

import json
from collections.abc import AsyncIterator

import httpx

from shared.adapter import TurnDone, TurnRequest
from shared.config import Config
from shared.logging import log_event

TIMEOUT_S = 120.0
TERMINAL_OUTCOMES = {
    "agreement",
    "human_callback",
    "human_followup",
    "wrong_person",
    "cease_contact",
    "verification_failed",
    "completed",
}


class DifyProxyHandler:
    """Streams turns through Dify's chat-messages Service API."""

    slug = "dify"
    streaming_native = True

    def __init__(self, config: Config) -> None:
        self.config = config
        self.client: httpx.AsyncClient | None = None
        self.conversations: dict[str, str] = {}
        self._last_state: dict[str, str] = {}
        self._variables_supported = True

    async def start(self) -> None:
        self.client = httpx.AsyncClient(
            timeout=TIMEOUT_S,
            headers={"Authorization": f"Bearer {self.config.dify_api_key}"},
        )

    async def stop(self) -> None:
        if self.client is not None:
            await self.client.aclose()

    async def handle_turn(self, request: TurnRequest) -> AsyncIterator[str | TurnDone]:
        payload = {
            "query": request.user_text,
            "inputs": {},
            "user": request.session_id,
            "conversation_id": self.conversations.get(request.session_id, ""),
            "response_mode": "streaming",
        }
        outcome: str | None = None
        async with self.client.stream(
            "POST", f"{self.config.dify_api_base}/chat-messages", json=payload
        ) as response:
            response.raise_for_status()
            async for line in response.aiter_lines():
                if not line.startswith("data:"):
                    continue
                try:
                    event = json.loads(line[5:].strip())
                except json.JSONDecodeError:
                    continue
                kind = event.get("event")
                if conversation_id := event.get("conversation_id"):
                    if request.session_id not in self.conversations:
                        self.conversations[request.session_id] = conversation_id
                        log_event(
                            "telemetry_link",
                            {"system": "dify", "conversation_id": conversation_id},
                        )
                if kind == "message":
                    answer = event.get("answer") or ""
                    if answer:
                        yield answer
                elif kind == "node_finished":
                    data = event.get("data") or {}
                    if data.get("node_type") == "tool":
                        log_event(
                            "tool_call",
                            {
                                "tool": data.get("title") or "platform_tool",
                                "status": data.get("status"),
                            },
                        )
                elif kind == "message_end":
                    usage = (event.get("metadata") or {}).get("usage") or {}
                    log_event(
                        "model_call",
                        {
                            "model": self.config.default_model,
                            "input_tokens": usage.get("prompt_tokens"),
                            "output_tokens": usage.get("completion_tokens"),
                            "total_price": usage.get("total_price"),
                            "fallback": False,
                        },
                    )
                elif kind == "error":
                    raise RuntimeError(f"dify error: {event.get('message', 'unknown')}")

        # Outcome/state live in Dify conversation variables; one read per turn
        # keeps the shared logs complete (logging only — still a dumb pipe).
        outcome = await self._log_conversation_state(request.session_id)
        if outcome in TERMINAL_OUTCOMES:
            yield TurnDone(outcome=outcome)

    async def _log_conversation_state(self, session_id: str) -> str | None:
        conversation_id = self.conversations.get(session_id)
        if not conversation_id or not self._variables_supported:
            return None
        try:
            response = await self.client.get(
                f"{self.config.dify_api_base}/conversations/{conversation_id}/variables",
                params={"user": session_id},
            )
            response.raise_for_status()
        except httpx.HTTPError as exc:
            self._variables_supported = False
            log_event("error", {"type": "dify_variables_unavailable", "detail": str(exc)})
            return None
        variables = {
            item.get("name"): item.get("value") for item in (response.json().get("data") or [])
        }
        state = variables.get("current_state")
        if state and state != self._last_state.get(session_id):
            log_event(
                "state_transition",
                {
                    "from": self._last_state.get(session_id, "?"),
                    "to": state,
                    "reason": "platform_reported",
                },
            )
            self._last_state[session_id] = state
        outcome = variables.get("outcome")
        return str(outcome) if outcome else None
