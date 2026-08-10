"""Proxy TurnHandler for the Langflow platform build (runtime=proxied).

Calls the v1 run API with ``?stream=true`` and forwards token events; if the
build turns out non-streaming for a branch, the final message text goes out
as one delta. A FRESH ``session_id`` per conversation is mandatory on
Langflow — the shared adapter's session ids satisfy that. State/outcome live
in the flow's per-session state file (read by the components inside the
container); the proxy logs only what the run API returns.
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


def _extract_message(payload: dict) -> str:
    """Dig the reply text out of the v1 run response shape."""
    try:
        outputs = payload["outputs"][0]["outputs"][0]
        results = outputs.get("results") or {}
        message = results.get("message") or {}
        return message.get("text") or message.get("data", {}).get("text") or ""
    except (KeyError, IndexError, TypeError):
        return ""


class LangflowProxyHandler:
    """Streams turns through Langflow's run API."""

    slug = "langflow"
    streaming_native = True

    def __init__(self, config: Config) -> None:
        self.config = config
        self.client: httpx.AsyncClient | None = None

    async def start(self) -> None:
        self.client = httpx.AsyncClient(
            timeout=TIMEOUT_S, headers={"x-api-key": self.config.langflow_api_key}
        )

    async def stop(self) -> None:
        if self.client is not None:
            await self.client.aclose()

    async def handle_turn(self, request: TurnRequest) -> AsyncIterator[str | TurnDone]:
        url = (
            f"{self.config.langflow_api_base}/api/v1/run/{self.config.langflow_flow_id}?stream=true"
        )
        body = {
            "input_value": request.user_text,
            "output_type": "chat",
            "input_type": "chat",
            "session_id": request.session_id,
        }
        streamed = False
        outcome: str | None = None
        async with self.client.stream("POST", url, json=body) as response:
            response.raise_for_status()
            content_type = response.headers.get("content-type", "")
            if "event-stream" in content_type or "ndjson" in content_type:
                async for line in response.aiter_lines():
                    line = line.removeprefix("data:").strip()
                    if not line:
                        continue
                    try:
                        event = json.loads(line)
                    except json.JSONDecodeError:
                        continue
                    if event.get("event") == "token" or "chunk" in event:
                        token = (
                            event.get("data", {}).get("chunk")
                            if "data" in event
                            else event.get("chunk")
                        ) or ""
                        if token:
                            streamed = True
                            yield token
                    elif event.get("event") == "end":
                        result = event.get("data", {}).get("result") or {}
                        outcome = result.get("outcome")
                        if not streamed:
                            text = _extract_message(result) or result.get("message", "")
                            if text:
                                yield text
            else:
                payload = json.loads(await response.aread())
                text = _extract_message(payload)
                if text:
                    yield text
                else:
                    log_event("error", {"type": "langflow_empty_reply"})

        if outcome and str(outcome) in TERMINAL_OUTCOMES:
            yield TurnDone(outcome=str(outcome))
