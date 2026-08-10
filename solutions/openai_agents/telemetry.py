"""Bridge: OpenAI Agents SDK trace processors → the local OTel provider.

The SDK's default processor keeps exporting to the OpenAI Traces dashboard
(grouped by our session ids via RunConfig.group_id); this bridge mirrors the
same spans locally so the notebook's observability matrix sees them. Bridge
spans carry ``riley.bridge=true`` so the matrix doesn't credit the SDK with
native OTLP.
"""

from typing import Any

from agents import TracingProcessor
from opentelemetry import trace as otel_trace


def _flatten(prefix: str, value: Any, out: dict) -> None:
    if isinstance(value, dict):
        for key, item in value.items():
            _flatten(f"{prefix}.{key}" if prefix else str(key), item, out)
    elif isinstance(value, (str, int, float, bool)):
        out[prefix] = value
    elif value is not None:
        out[prefix] = str(value)[:512]


class OtelBridgeProcessor(TracingProcessor):
    """Mirrors SDK traces/spans onto OpenTelemetry (fail-silent everywhere)."""

    def __init__(self, tracer: otel_trace.Tracer) -> None:
        self._tracer = tracer
        self._live: dict[str, otel_trace.Span] = {}

    def on_trace_start(self, sdk_trace) -> None:
        try:
            span = self._tracer.start_span(
                getattr(sdk_trace, "name", "openai-agents-trace"),
                attributes={
                    "riley.bridge": True,
                    "openai.trace_id": getattr(sdk_trace, "trace_id", ""),
                    "openai.group_id": getattr(sdk_trace, "group_id", "") or "",
                },
            )
            self._live[getattr(sdk_trace, "trace_id", "root")] = span
        except Exception:
            pass

    def on_trace_end(self, sdk_trace) -> None:
        span = self._live.pop(getattr(sdk_trace, "trace_id", "root"), None)
        if span is not None:
            span.end()

    def on_span_start(self, sdk_span) -> None:
        try:
            parent = self._live.get(
                getattr(sdk_span, "parent_id", None) or getattr(sdk_span, "trace_id", "")
            )
            context = otel_trace.set_span_in_context(parent) if parent is not None else None
            name = type(getattr(sdk_span, "span_data", sdk_span)).__name__
            span = self._tracer.start_span(f"openai.{name}", context=context)
            span.set_attribute("riley.bridge", True)
            self._live[getattr(sdk_span, "span_id", str(id(sdk_span)))] = span
        except Exception:
            pass

    def on_span_end(self, sdk_span) -> None:
        span = self._live.pop(getattr(sdk_span, "span_id", str(id(sdk_span))), None)
        if span is None:
            return
        try:
            data = getattr(sdk_span, "span_data", None)
            export = getattr(data, "export", None)
            if callable(export):
                attributes: dict = {}
                _flatten("openai", export(), attributes)
                for key, value in attributes.items():
                    span.set_attribute(key, value)
        except Exception:
            pass
        finally:
            span.end()

    def force_flush(self) -> None:  # noqa: D102 — SDK hook, fail-silent
        return

    def shutdown(self) -> None:  # noqa: D102
        for span in self._live.values():
            try:
                span.end()
            except Exception:
                pass
        self._live.clear()
