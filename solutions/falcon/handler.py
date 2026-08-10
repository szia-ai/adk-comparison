"""Proxy TurnHandler for the Falcon Builder SaaS build (runtime=proxied).

One webhook POST per turn → ``{"reply", "state", "outcome"}``. No streaming
exists on Falcon webhooks; TTFT is degenerate. Budget note: every turn costs
1 + N helper-workflow executions of the 250/month free tier — keep UAT at
``SESSIONS=1`` (fairness rule 6) and avoid the Slack-approval branch in
proxied runs (it parks executions for minutes).
"""

from collections.abc import AsyncIterator

import httpx

from shared.adapter import TurnDone, TurnRequest
from shared.config import Config
from shared.logging import log_event

TIMEOUT_S = 300.0  # Slack send-and-wait branches can park runs


class FalconProxyHandler:
    """Forwards turns to the riley-collector webhook and relays reply + state."""

    slug = "falcon"
    streaming_native = False

    def __init__(self, config: Config) -> None:
        self.config = config
        self.client: httpx.AsyncClient | None = None
        self._last_state: dict[str, str] = {}

    async def start(self) -> None:
        headers = {}
        if self.config.falcon_token:
            headers["Authorization"] = f"Bearer {self.config.falcon_token}"
        self.client = httpx.AsyncClient(timeout=TIMEOUT_S, headers=headers)

    async def stop(self) -> None:
        if self.client is not None:
            await self.client.aclose()

    async def handle_turn(self, request: TurnRequest) -> AsyncIterator[str | TurnDone]:
        response = await self.client.post(
            self.config.falcon_webhook_url,
            json={
                "session_id": request.session_id,
                "debtor_id": self.config.falcon_debtor_id,
                "message": request.user_text,
            },
        )
        response.raise_for_status()
        body = response.json()
        reply = body.get("reply") or ""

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
