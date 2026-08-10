"""Shared OpenTelemetry plumbing for the native-telemetry comparison track.

Framework-free (opentelemetry-sdk only). Each solution initializes its own
native telemetry in its ``app.py``; this module supplies the local OTLP
export path, the span processor that stamps our correlation ids, and a status
registry the adapter snapshots into every ``session_start``.

Everything here is fail-silent by design: a missing collector, a broken
exporter, or a disabled knob must never prevent a backend from starting or
slow a turn beyond the bounded export timeouts.
"""

import os
from typing import Any

from opentelemetry import trace
from opentelemetry.sdk.resources import Resource
from opentelemetry.sdk.trace import SpanProcessor, TracerProvider
from opentelemetry.sdk.trace.export import BatchSpanProcessor

from shared.config import Config
from shared.logging import current_turn_binding

EXPORT_TIMEOUT_S = 5

_status: dict[str, dict] = {}


class RileyContextSpanProcessor(SpanProcessor):
    """Stamps the bound turn's ids onto every span started in its context."""

    def on_start(self, span, parent_context=None) -> None:
        binding = current_turn_binding()
        if binding is None:
            return
        span.set_attribute("riley.session_id", binding.session_id)
        span.set_attribute("riley.turn_id", binding.turn_id)
        span.set_attribute("riley.run_type", binding.run_type)

    def on_end(self, span) -> None:  # noqa: D102 — no-op
        return

    def shutdown(self) -> None:  # noqa: D102
        return

    def force_flush(self, timeout_millis: int = 30000) -> bool:  # noqa: D102
        return True


def _pin_failfast_env(config: Config) -> None:
    """Bounded timeouts for frameworks that read OTel env vars directly."""
    os.environ.setdefault("OTEL_EXPORTER_OTLP_PROTOCOL", "http/protobuf")
    os.environ.setdefault("OTEL_EXPORTER_OTLP_ENDPOINT", config.otel_endpoint)
    os.environ.setdefault("OTEL_EXPORTER_OTLP_TIMEOUT", str(EXPORT_TIMEOUT_S))
    os.environ.setdefault("OTEL_BSP_EXPORT_TIMEOUT", str(EXPORT_TIMEOUT_S * 1000))


def otlp_span_processor(config: Config) -> BatchSpanProcessor:
    """A bounded-timeout OTLP/http processor for frameworks that accept one."""
    from opentelemetry.exporter.otlp.proto.http.trace_exporter import OTLPSpanExporter

    exporter = OTLPSpanExporter(
        endpoint=f"{config.otel_endpoint}/v1/traces", timeout=EXPORT_TIMEOUT_S
    )
    return BatchSpanProcessor(exporter, export_timeout_millis=EXPORT_TIMEOUT_S * 1000)


def init_tracer_provider(slug: str, runtime: str, config: Config) -> TracerProvider | None:
    """Create + register the process tracer provider for a solution.

    Returns None (and records status) when TELEMETRY_ENABLED=false. Never
    raises: exporter problems surface later as dropped spans, not crashes.
    """
    if not config.telemetry_enabled:
        set_status(slug, enabled=False, mechanism="disabled (TELEMETRY_ENABLED=false)")
        return None
    _pin_failfast_env(config)
    provider = TracerProvider(
        resource=Resource.create(
            {
                "service.name": f"riley-{slug}",
                "service.namespace": "adk-comparison",
                "riley.solution": slug,
                "riley.runtime": runtime,
            }
        )
    )
    provider.add_span_processor(otlp_span_processor(config))
    provider.add_span_processor(RileyContextSpanProcessor())
    trace.set_tracer_provider(provider)
    set_status(slug, enabled=True, mechanism="otel", otlp_endpoint=config.otel_endpoint)
    return provider


def attach_context_processor() -> None:
    """Add the riley-id processor to a provider a framework registered itself."""
    provider = trace.get_tracer_provider()
    add = getattr(provider, "add_span_processor", None)
    if add is not None:
        add(RileyContextSpanProcessor())


def pin_env(config: Config, slug: str | None = None, runtime: str = "embedded") -> None:
    """Pin OTel env defaults for frameworks that build their pipeline from env.

    Args:
        config: Shared config supplying the collector endpoint.
        slug: When given, also pins the ``riley-<slug>`` service identity —
            env-native frameworks otherwise export their own package name as
            ``service.name`` and the analyzer can't attribute their spans.
        runtime: Recorded as ``riley.runtime`` alongside the slug.
    """
    _pin_failfast_env(config)
    if slug is not None:
        os.environ.setdefault("OTEL_SERVICE_NAME", f"riley-{slug}")
        os.environ.setdefault(
            "OTEL_RESOURCE_ATTRIBUTES", f"riley.solution={slug},riley.runtime={runtime}"
        )


def guarded_init(slug: str, initializer) -> None:
    """Run a solution's telemetry initializer; failures become status, not crashes."""
    try:
        initializer()
    except Exception as exc:
        set_status(slug, enabled=False, mechanism=f"init failed: {exc!r:.200}")


def set_status(slug: str, **fields: Any) -> None:
    """Record a solution's telemetry posture (snapshotted into session_start)."""
    _status.setdefault(slug, {}).update(fields)


def get_status(slug: str) -> dict:
    """The telemetry status for a solution (empty dict when never initialized)."""
    return dict(_status.get(slug, {}))


def flush(timeout_ms: int = 2000) -> None:
    """Best-effort bounded flush of the global provider (adapter shutdown)."""
    provider = trace.get_tracer_provider()
    force = getattr(provider, "force_flush", None)
    if force is None:
        return
    try:
        force(timeout_millis=timeout_ms)
    except Exception:
        pass
