"""ASGI entrypoint: `make google-adk-backend` serves this on port 8105."""

from shared import telemetry
from shared.adapter import create_adapter_app
from shared.config import load_config
from solutions.google_adk.handler import GoogleAdkHandler

_config = load_config()


def _init_telemetry() -> None:
    if not _config.telemetry_enabled:
        telemetry.set_status("google-adk", enabled=False, mechanism="disabled")
        return
    import os

    telemetry.pin_env(_config, slug="google-adk")
    os.environ.setdefault(
        "OTEL_EXPORTER_OTLP_TRACES_ENDPOINT", f"{_config.otel_endpoint}/v1/traces"
    )
    from google.adk.telemetry.setup import maybe_set_otel_providers

    maybe_set_otel_providers()
    telemetry.attach_context_processor()
    telemetry.set_status(
        "google-adk",
        enabled=True,
        mechanism="adk otel setup (native, env-driven)",
        otlp_endpoint=_config.otel_endpoint,
        cloud_sinks=[],
        content_capture="off (adk span-content default)",
    )


telemetry.guarded_init("google-adk", _init_telemetry)
app = create_adapter_app(GoogleAdkHandler(_config), _config)
