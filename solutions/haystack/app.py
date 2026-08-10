"""ASGI entrypoint: `make haystack-backend` serves this on port 8108."""

from shared import telemetry
from shared.adapter import create_adapter_app
from shared.config import SOLUTION_RUNTIME, load_config
from solutions.haystack.handler import HaystackHandler

_config = load_config()


def _init_telemetry() -> None:
    if not _config.telemetry_enabled:
        telemetry.set_status("haystack", enabled=False, mechanism="disabled")
        return
    from opentelemetry import trace as otel_trace

    from solutions.haystack.telemetry import enable

    telemetry.init_tracer_provider("haystack", SOLUTION_RUNTIME["haystack"], _config)
    enable(otel_trace.get_tracer("riley-haystack"))
    telemetry.set_status(
        "haystack",
        enabled=True,
        mechanism="custom Tracer adapter (3.0 ships no OTel tracer)",
        otlp_endpoint=_config.otel_endpoint,
        cloud_sinks=[],
        content_capture="off (HAYSTACK_CONTENT_TRACING_ENABLED unset)",
    )


telemetry.guarded_init("haystack", _init_telemetry)
app = create_adapter_app(HaystackHandler(_config), _config)
