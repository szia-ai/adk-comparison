"""Haystack Tracer → OpenTelemetry adapter.

haystack-ai 3.0 ships no OTel tracer (verified at this pin), so this small
adapter implements the ``haystack.tracing`` protocol on top of the local
provider. Content tags stay governed by HAYSTACK_CONTENT_TRACING_ENABLED
(unset → off), matching the repo's masking-first policy.
"""

import contextlib

from haystack import tracing as haystack_tracing
from opentelemetry import trace as otel_trace


def _to_attribute(value):
    if isinstance(value, (str, int, float, bool)):
        return value
    return str(value)[:512]


class RileyOtelSpan(haystack_tracing.Span):
    """Wraps one OTel span behind haystack's Span protocol."""

    def __init__(self, otel_span) -> None:
        self._span = otel_span

    def set_tag(self, key: str, value) -> None:
        try:
            self._span.set_attribute(key, _to_attribute(value))
        except Exception:
            pass

    def raw_span(self):
        return self._span


class RileyOtelTracer(haystack_tracing.Tracer):
    """Routes haystack component/pipeline spans onto the local provider."""

    def __init__(self, tracer: otel_trace.Tracer) -> None:
        self._tracer = tracer

    @contextlib.contextmanager
    def trace(self, operation_name: str, tags=None, parent_span=None):
        with self._tracer.start_as_current_span(
            operation_name, attributes={"riley.bridge": True}
        ) as otel_span:
            span = RileyOtelSpan(otel_span)
            if tags:
                span.set_tags(tags)
            yield span

    def current_span(self):
        active = otel_trace.get_current_span()
        if active is otel_trace.INVALID_SPAN:
            return None
        return RileyOtelSpan(active)


def enable(tracer: otel_trace.Tracer) -> None:
    """Install the adapter as haystack's global tracer."""
    haystack_tracing.enable_tracing(RileyOtelTracer(tracer))
