"""Proxy TurnHandler for the n8n platform build (runtime=proxied).

Dumb pipe to the published Chat Trigger webhook: one POST per turn, no
streaming (the workflow's structured-output parsing needs full replies), so
the adapter synthesizes a single-chunk SSE and flags TTFT degenerate. The
workflow's final Set node returns ``{"output", "state", "outcome"}`` — the
only telemetry the proxy can honestly log; model/tool events stay in n8n's
own execution log (see docs/n8n/).
"""

from collections.abc import AsyncIterator

import httpx

from shared.adapter import TurnDone, TurnRequest
from shared.config import Config
from shared.logging import log_event

TIMEOUT_S = 120.0


class N8nProxyHandler:
    """Forwards turns to the n8n chat webhook and relays reply + state."""

    slug = "n8n"
    streaming_native = False

    def __init__(self, config: Config) -> None:
        self.config = config
        self.client: httpx.AsyncClient | None = None
        self._last_state: dict[str, str] = {}

    async def start(self) -> None:
        auth = None
        if self.config.n8n_chat_auth_user and self.config.n8n_chat_auth_password:
            auth = httpx.BasicAuth(
                self.config.n8n_chat_auth_user, self.config.n8n_chat_auth_password
            )
        self.client = httpx.AsyncClient(timeout=TIMEOUT_S, auth=auth)

    async def stop(self) -> None:
        if self.client is not None:
            await self.client.aclose()

    async def handle_turn(self, request: TurnRequest) -> AsyncIterator[str | TurnDone]:
        response = await self.client.post(
            self.config.n8n_chat_webhook_url,
            json={
                "action": "sendMessage",
                "chatInput": request.user_text,
                "sessionId": request.session_id,
            },
        )
        response.raise_for_status()
        body = response.json()
        if isinstance(body, list):  # n8n may wrap the last node's items
            body = body[0] if body else {}
        reply = body.get("output") or body.get("text") or body.get("reply") or ""

        state = body.get("state")
        if state and state != self._last_state.get(request.session_id):
            log_event(
                "state_transition",
                {
                    "from": self._last_state.get(request.session_id, "?"),
                    "to": state,
                    "reason": "platform_reported",
                },
            )
            self._last_state[request.session_id] = state

        yield reply
        outcome = body.get("outcome")
        if outcome:
            yield TurnDone(outcome=str(outcome))
