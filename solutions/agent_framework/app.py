"""ASGI entrypoint: `make agent-framework-backend` serves this on port 8107."""

from shared import telemetry
from shared.adapter import create_adapter_app
from shared.config import load_config
from solutions.agent_framework.handler import AgentFrameworkHandler

_config = load_config()


def _init_telemetry() -> None:
    if not _config.telemetry_enabled:
        telemetry.set_status("agent-framework", enabled=False, mechanism="disabled")
        return
    import os

    telemetry.pin_env(_config, slug="agent-framework")
    os.environ.setdefault("ENABLE_INSTRUMENTATION", "true")
    # ENABLE_SENSITIVE_DATA stays unset: no prompt/completion content in spans.
    from agent_framework.observability import configure_otel_providers

    configure_otel_providers()
    telemetry.attach_context_processor()
    telemetry.set_status(
        "agent-framework",
        enabled=True,
        mechanism="agent_framework.observability (native)",
        otlp_endpoint=_config.otel_endpoint,
        cloud_sinks=[],
        content_capture="off (ENABLE_SENSITIVE_DATA unset)",
    )


telemetry.guarded_init("agent-framework", _init_telemetry)
app = create_adapter_app(AgentFrameworkHandler(_config), _config)
