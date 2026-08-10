"""Hook providers: the PhaseGate (deterministic tool firewall) + logging + fallback.

Strands has no multi-agent topology here — one agent sees the whole prompt —
so the compliance load sits on `BeforeToolCallEvent`: any tool outside the
current phase's allowlist is cancelled before it executes, and the cancel
message steers the model back on script.
"""

import time

from strands.hooks import (
    AfterModelCallEvent,
    AfterToolCallEvent,
    BeforeModelCallEvent,
    BeforeToolCallEvent,
    HookProvider,
    HookRegistry,
)

from shared.logging import log_event


def _usage_field(usage, snake: str, camel: str):
    """Token counts arrive as attrs or camelCase dict keys depending on provider."""
    if usage is None:
        return None
    if isinstance(usage, dict):
        return usage.get(snake, usage.get(camel))
    return getattr(usage, snake, None)


class PhaseGate(HookProvider):
    """Cancels out-of-phase tool calls; the prompt describes the FSM, this enforces it."""

    def __init__(self, allowed: dict[str, frozenset[str]]) -> None:
        self.allowed = allowed

    def register_hooks(self, registry: HookRegistry, **kwargs) -> None:
        registry.add_callback(BeforeToolCallEvent, self.gate)

    def gate(self, event: BeforeToolCallEvent) -> None:
        phase = str(event.agent.state.get("phase") or "GREETING")
        tool_name = event.tool_use.get("name", "?")
        if tool_name not in self.allowed.get(phase, frozenset()):
            log_event(
                "guardrail",
                {"kind": "out_of_phase_tool", "tool": tool_name, "phase": phase},
            )
            event.cancel_tool = (
                f"POLICY: {tool_name} is not allowed in the {phase} state. "
                f"Allowed now: {sorted(self.allowed.get(phase, frozenset()))}. "
                "Follow the current state's playbook."
            )


class ModelCallLogger(HookProvider):
    """Logs one model_call per round trip (latency; token usage where exposed)."""

    def __init__(self, model_id: str) -> None:
        self.model_id = model_id
        self._started: float | None = None
        self._last_input = 0
        self._last_output = 0

    def register_hooks(self, registry: HookRegistry, **kwargs) -> None:
        registry.add_callback(BeforeModelCallEvent, self._before)
        registry.add_callback(AfterModelCallEvent, self._after)

    def _before(self, event: BeforeModelCallEvent) -> None:
        self._started = time.monotonic()

    def _after(self, event: AfterModelCallEvent) -> None:
        latency = None
        if self._started is not None:
            latency = round((time.monotonic() - self._started) * 1000, 1)
            self._started = None
        # stop_response carries no usage; the agent accumulates it in
        # event_loop_metrics — log per-call deltas against our last snapshot.
        metrics = getattr(event.agent, "event_loop_metrics", None)
        totals = getattr(metrics, "accumulated_usage", None) or {}
        input_total = _usage_field(totals, "input_tokens", "inputTokens") or 0
        output_total = _usage_field(totals, "output_tokens", "outputTokens") or 0
        log_event(
            "model_call",
            {
                "model": self.model_id,
                "latency_ms": latency,
                "input_tokens": max(0, input_total - self._last_input) or None,
                "output_tokens": max(0, output_total - self._last_output) or None,
                "fallback": False,
                "error": str(event.exception) if event.exception else None,
            },
        )
        self._last_input, self._last_output = input_total, output_total


class ToolErrorLogger(HookProvider):
    """Surfaces tool exceptions into the shared error log."""

    def register_hooks(self, registry: HookRegistry, **kwargs) -> None:
        registry.add_callback(AfterToolCallEvent, self._after)

    def _after(self, event: AfterToolCallEvent) -> None:
        if event.exception is not None:
            log_event(
                "error",
                {
                    "type": "tool_exception",
                    "tool": event.tool_use.get("name", "?"),
                    "detail": str(event.exception),
                },
            )
