"""ASGI entrypoint: `make openai-agents-backend` serves this on port 8104."""

from shared import telemetry
from shared.adapter import create_adapter_app
from shared.config import SOLUTION_RUNTIME, load_config
from solutions.openai_agents.handler import OpenAIAgentsHandler

_config = load_config()


def _init_telemetry() -> None:
    if not _config.telemetry_enabled:
        telemetry.set_status("openai-agents", enabled=False, mechanism="disabled")
        return
    from agents import add_trace_processor
    from opentelemetry import trace as otel_trace

    from solutions.openai_agents.telemetry import OtelBridgeProcessor

    provider = telemetry.init_tracer_provider(
        "openai-agents", SOLUTION_RUNTIME["openai-agents"], _config
    )
    add_trace_processor(OtelBridgeProcessor(otel_trace.get_tracer("riley-openai-agents")))
    telemetry.set_status(
        "openai-agents",
        enabled=provider is not None,
        mechanism="sdk-traces + otel bridge (riley.bridge=true)",
        cloud_sinks=["openai-traces-dashboard"],  # default SDK export, grouped by session_id
        content_capture="on (dashboard); bridge copies exported attrs",
    )


telemetry.guarded_init("openai-agents", _init_telemetry)
app = create_adapter_app(OpenAIAgentsHandler(_config), _config)
