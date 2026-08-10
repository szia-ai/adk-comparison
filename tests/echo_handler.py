"""Trivial TurnHandler used to smoke-test the shared adapter without any LLM.

Streams the last user message back word by word, logs one synthetic
state_transition through the contextvar binding, and reports a terminal
outcome when the user says goodbye. Deliberately non-compliant with the
business rules — the UAT harness must FAIL against it (that's a test too).
"""

import asyncio
from collections.abc import AsyncIterator

from shared.adapter import TurnDone, TurnRequest
from shared.logging import log_event


class EchoHandler:
    """Echoes user input; exercises deltas, events, and outcome plumbing."""

    slug = "pydantic-ai"  # any embedded slug works; tests point logs at a tmp dir
    streaming_native = True

    async def start(self) -> None:
        return None

    async def stop(self) -> None:
        return None

    async def handle_turn(self, request: TurnRequest) -> AsyncIterator[str | TurnDone]:
        log_event("state_transition", {"from": "GREETING", "to": "GREETING", "echo": True})
        for word in request.user_text.split():
            await asyncio.sleep(0.001)
            yield word + " "
        if "bye" in request.user_text.lower():
            yield TurnDone(outcome="completed")
