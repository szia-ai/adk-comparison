"""ASGI entrypoint: `make pydantic-ai-backend` serves this on port 8101."""

from shared import telemetry
from shared.adapter import create_adapter_app
from shared.config import load_config
from solutions.pydantic_ai.handler import PydanticAiHandler

_config = load_config()


def _init_telemetry() -> None:
    if not _config.telemetry_enabled:
        telemetry.set_status("pydantic-ai", enabled=False, mechanism="disabled")
        return
    import logfire

    logfire.configure(
        service_name="riley-pydantic-ai",
        send_to_logfire="if-token-present",
        console=False,
        additional_span_processors=[
            telemetry.otlp_span_processor(_config),
            telemetry.RileyContextSpanProcessor(),
        ],
    )
    logfire.instrument_pydantic_ai()
    telemetry.set_status(
        "pydantic-ai",
        enabled=True,
        mechanism="logfire (native, OTel-based)",
        otlp_endpoint=_config.otel_endpoint,
        cloud_sinks=["logfire"] if _config.logfire_token else [],
        content_capture="on (logfire scrubbing defaults)",
    )


telemetry.guarded_init("pydantic-ai", _init_telemetry)
app = create_adapter_app(PydanticAiHandler(_config), _config)
