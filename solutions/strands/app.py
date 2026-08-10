"""ASGI entrypoint: `make strands-backend` serves this on port 8103."""

from shared import telemetry
from shared.adapter import create_adapter_app
from shared.config import load_config
from solutions.strands.handler import StrandsHandler

_config = load_config()


def _init_telemetry() -> None:
    if not _config.telemetry_enabled:
        telemetry.set_status("strands", enabled=False, mechanism="disabled")
        return
    from strands.telemetry import StrandsTelemetry

    telemetry.pin_env(_config, slug="strands")
    StrandsTelemetry().setup_otlp_exporter()
    telemetry.attach_context_processor()
    telemetry.set_status(
        "strands",
        enabled=True,
        mechanism="StrandsTelemetry (native OTLP)",
        otlp_endpoint=_config.otel_endpoint,
        cloud_sinks=[],
        content_capture="gen_ai semconv (verify default on live run)",
    )


telemetry.guarded_init("strands", _init_telemetry)
app = create_adapter_app(StrandsHandler(_config), _config)
