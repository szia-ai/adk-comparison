"""RunHooks → shared JSONL logging (model calls; tools log themselves)."""

import time
from typing import Any

from agents import Agent, RunContextWrapper, RunHooks

from shared.logging import log_event


class RileyRunHooks(RunHooks):
    """Logs one model_call per LLM round trip with usage and latency."""

    def __init__(self, default_model: str) -> None:
        self.default_model = default_model
        self._llm_started: float | None = None

    async def on_llm_start(self, context: RunContextWrapper, agent: Agent, *args: Any) -> None:
        self._llm_started = time.monotonic()

    async def on_llm_end(self, context: RunContextWrapper, agent: Agent, response: Any) -> None:
        usage = getattr(response, "usage", None)
        latency = None
        if self._llm_started is not None:
            latency = round((time.monotonic() - self._llm_started) * 1000, 1)
            self._llm_started = None
        log_event(
            "model_call",
            {
                "model": self.default_model,
                "agent": agent.name,
                "latency_ms": latency,
                "input_tokens": getattr(usage, "input_tokens", None),
                "output_tokens": getattr(usage, "output_tokens", None),
                "fallback": False,
            },
        )
