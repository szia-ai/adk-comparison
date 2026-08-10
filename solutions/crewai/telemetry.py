"""Bridge: crewai event bus → the local OTel provider.

crewai's flagship tracing lives behind an app.crewai.com login and it ships
no OTLP export, so this listener mirrors LLM/tool events as OTel spans
(``riley.bridge=true``; no message bodies — conservative PII stance).

crewai dispatches sync handlers on a shared thread pool, so the Started and
Completed handlers for one call may run on different threads: LLM spans pair
via the event's required ``call_id``; tool spans are created retroactively
from the finish event's own timestamps and need no pairing at all.
"""

import threading
from datetime import datetime

from opentelemetry import trace as otel_trace

MAX_OPEN_SPANS = 256


def _epoch_ns(moment: datetime | None) -> int | None:
    if moment is None:
        return None
    return int(moment.timestamp() * 1e9)


class RileyCrewTelemetryBridge:
    """Registers event-bus listeners that emit OTel spans."""

    def __init__(self, tracer: otel_trace.Tracer) -> None:
        self._tracer = tracer
        self._lock = threading.Lock()
        self._open_spans: dict[str, otel_trace.Span] = {}

    def _open(self, key: str, name: str, **attributes) -> None:
        try:
            span = self._tracer.start_span(name)
            span.set_attribute("riley.bridge", True)
            for attr, value in attributes.items():
                if value is not None:
                    span.set_attribute(attr, value)
            orphaned: list[otel_trace.Span] = []
            with self._lock:
                previous = self._open_spans.pop(key, None)
                if previous is not None:
                    orphaned.append(previous)
                self._open_spans[key] = span
                # Bound the dict: a Completed event that never arrives (crash,
                # dropped handler) must not leak spans for the process life.
                while len(self._open_spans) > MAX_OPEN_SPANS:
                    oldest_key = next(iter(self._open_spans))
                    orphaned.append(self._open_spans.pop(oldest_key))
            for stale in orphaned:
                stale.end()
        except Exception:
            pass

    def _close(self, key: str, **attributes) -> None:
        with self._lock:
            span = self._open_spans.pop(key, None)
        if span is None:
            return
        try:
            for attr, value in attributes.items():
                if value is not None:
                    span.set_attribute(attr, value)
        finally:
            span.end()

    def _emit_span(
        self, name: str, start: datetime | None, end: datetime | None, **attributes
    ) -> None:
        """One retroactive span from an event carrying its own timestamps."""
        try:
            span = self._tracer.start_span(name, start_time=_epoch_ns(start))
            span.set_attribute("riley.bridge", True)
            for attr, value in attributes.items():
                if value is not None:
                    span.set_attribute(attr, value)
            span.end(end_time=_epoch_ns(end))
        except Exception:
            pass

    def register(self) -> None:
        """Attach to the global crewai event bus (import deferred: heavy)."""
        from crewai.events import crewai_event_bus
        from crewai.events.types.llm_events import (
            LLMCallCompletedEvent,
            LLMCallFailedEvent,
            LLMCallStartedEvent,
        )
        from crewai.events.types.tool_usage_events import (
            ToolUsageErrorEvent,
            ToolUsageFinishedEvent,
        )

        bus = crewai_event_bus

        def _call_key(event) -> str:
            return str(getattr(event, "call_id", "") or "unkeyed")

        @bus.on(LLMCallStartedEvent)
        def _llm_started(source, event) -> None:
            self._open(
                _call_key(event),
                "crewai.llm_call",
                **{"gen_ai.request.model": getattr(event, "model", None)},
            )

        @bus.on(LLMCallCompletedEvent)
        def _llm_completed(source, event) -> None:
            usage = getattr(event, "usage", None) or {}
            self._close(
                _call_key(event),
                **{
                    "gen_ai.response.model": getattr(event, "model", None),
                    "gen_ai.usage.input_tokens": usage.get("prompt_tokens"),
                    "gen_ai.usage.output_tokens": usage.get("completion_tokens"),
                },
            )

        @bus.on(LLMCallFailedEvent)
        def _llm_failed(source, event) -> None:
            self._close(_call_key(event), error=str(getattr(event, "error", ""))[:200])

        @bus.on(ToolUsageFinishedEvent)
        def _tool_finished(source, event) -> None:
            self._emit_span(
                "crewai.tool",
                getattr(event, "started_at", None),
                getattr(event, "finished_at", None),
                **{"gen_ai.tool.name": getattr(event, "tool_name", None)},
            )

        @bus.on(ToolUsageErrorEvent)
        def _tool_error(source, event) -> None:
            self._emit_span(
                "crewai.tool",
                None,
                None,
                **{
                    "gen_ai.tool.name": getattr(event, "tool_name", None),
                    "error": str(getattr(event, "error", ""))[:200],
                },
            )
