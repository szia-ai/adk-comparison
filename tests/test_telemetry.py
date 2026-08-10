"""Offline tests for shared/telemetry.py: knob, fail-safety, correlation."""

import time
from dataclasses import replace

import pytest
from opentelemetry.sdk.trace import TracerProvider
from opentelemetry.sdk.trace.export import SimpleSpanProcessor
from opentelemetry.sdk.trace.export.in_memory_span_exporter import InMemorySpanExporter

from shared import telemetry
from shared.logging import JsonlLogger, bind_turn, unbind_turn


def test_disabled_knob_returns_none_and_records_status(test_config):
    config = replace(test_config, telemetry_enabled=False)
    provider = telemetry.init_tracer_provider("pydantic-ai", "embedded", config)
    assert provider is None
    assert telemetry.get_status("pydantic-ai")["enabled"] is False


def test_enabled_knob_builds_provider(test_config):
    config = replace(test_config, telemetry_enabled=True, otel_endpoint="http://127.0.0.1:1")
    provider = telemetry.init_tracer_provider("strands", "embedded", config)
    assert provider is not None
    status = telemetry.get_status("strands")
    assert status["enabled"] is True and status["mechanism"] == "otel"


def test_flush_is_bounded_with_dead_collector(test_config):
    """A closed port must never wedge shutdown beyond the bounded timeout."""
    config = replace(test_config, telemetry_enabled=True, otel_endpoint="http://127.0.0.1:1")
    provider = telemetry.init_tracer_provider("haystack", "embedded", config)
    tracer = provider.get_tracer("test")
    with tracer.start_as_current_span("doomed-span"):
        pass
    started = time.monotonic()
    telemetry.flush(timeout_ms=2000)
    assert time.monotonic() - started < 10  # bounded, not the 30s default


def test_guarded_init_swallows_failures():
    def boom() -> None:
        raise RuntimeError("exporter exploded")

    telemetry.guarded_init("crewai", boom)
    status = telemetry.get_status("crewai")
    assert status["enabled"] is False and "exploded" in status["mechanism"]


def test_context_processor_stamps_riley_ids(test_config, tmp_path):
    exporter = InMemorySpanExporter()
    provider = TracerProvider()
    provider.add_span_processor(telemetry.RileyContextSpanProcessor())
    provider.add_span_processor(SimpleSpanProcessor(exporter))
    tracer = provider.get_tracer("test")

    logger = JsonlLogger(
        solution="strands",
        runtime="embedded",
        mode="text",
        model="test",
        log_dir=tmp_path,
    )
    bound = bind_turn(logger, session_id="tele-s1", turn_id="t-0007", run_type="uat")
    with tracer.start_as_current_span("bound-span"):
        pass
    unbind_turn(bound)
    with tracer.start_as_current_span("unbound-span"):
        pass
    logger.close()

    spans = {span.name: span for span in exporter.get_finished_spans()}
    assert spans["bound-span"].attributes["riley.session_id"] == "tele-s1"
    assert spans["bound-span"].attributes["riley.turn_id"] == "t-0007"
    assert "riley.session_id" not in (spans["unbound-span"].attributes or {})


def test_crewai_bridge_pairs_across_threads():
    """crewai dispatches handlers on a pool: pairing must be key-, not thread-based."""
    import threading

    from solutions.crewai.telemetry import RileyCrewTelemetryBridge

    exporter = InMemorySpanExporter()
    provider = TracerProvider()
    provider.add_span_processor(SimpleSpanProcessor(exporter))
    bridge = RileyCrewTelemetryBridge(provider.get_tracer("test"))

    bridge._open("call-1", "crewai.llm_call", **{"gen_ai.request.model": "m"})
    closer = threading.Thread(
        target=bridge._close, args=("call-1",), kwargs={"gen_ai.usage.input_tokens": 5}
    )
    closer.start()
    closer.join()

    spans = exporter.get_finished_spans()
    assert len(spans) == 1
    assert spans[0].attributes["riley.bridge"] is True
    assert spans[0].attributes["gen_ai.usage.input_tokens"] == 5
    bridge._close("call-1")  # double-close is a silent no-op
    assert len(exporter.get_finished_spans()) == 1


def test_crewai_bridge_retro_tool_span_uses_event_timestamps():
    from datetime import datetime, timedelta

    from solutions.crewai.telemetry import RileyCrewTelemetryBridge

    exporter = InMemorySpanExporter()
    provider = TracerProvider()
    provider.add_span_processor(SimpleSpanProcessor(exporter))
    bridge = RileyCrewTelemetryBridge(provider.get_tracer("test"))

    finished_at = datetime.now()
    bridge._emit_span(
        "crewai.tool",
        finished_at - timedelta(seconds=2),
        finished_at,
        **{"gen_ai.tool.name": "objection_kb_search"},
    )
    span = exporter.get_finished_spans()[0]
    assert span.attributes["riley.bridge"] is True
    assert span.attributes["gen_ai.tool.name"] == "objection_kb_search"
    duration_ns = span.end_time - span.start_time
    assert 1.5e9 < duration_ns < 2.5e9  # honors the event's own timestamps


def test_telemetry_link_event_accepted(tmp_path):
    logger = JsonlLogger(
        solution="dify", runtime="proxied", mode="text", model="test", log_dir=tmp_path
    )
    logger.emit(
        "telemetry_link",
        session_id="s1",
        payload={"system": "dify", "conversation_id": "c-42"},
    )
    logger.close()
    assert "telemetry_link" in logger.path.read_text()
    with pytest.raises(ValueError):
        JsonlLogger(
            solution="dify", runtime="proxied", mode="text", model="t", log_dir=tmp_path
        ).emit("telemetry_spam", session_id="s1")
