"""ASGI entrypoint: `make langgraph-backend` serves this on port 8102."""

import os

from shared import telemetry
from shared.adapter import create_adapter_app
from shared.config import SOLUTION_RUNTIME, load_config

_config = load_config()


def _init_telemetry() -> None:
    if not _config.telemetry_enabled:
        telemetry.set_status("langgraph", enabled=False, mechanism="disabled")
        return
    cloud = bool(_config.langsmith_api_key)
    if cloud:
        # Flagship: LangSmith cloud + its OTel side-channel into our provider.
        os.environ.setdefault("LANGSMITH_TRACING", "true")
        os.environ.setdefault("LANGSMITH_OTEL_ENABLED", "true")
        os.environ.setdefault("LANGSMITH_PROJECT", "riley-langgraph")
    telemetry.init_tracer_provider("langgraph", SOLUTION_RUNTIME["langgraph"], _config)
    telemetry.set_status(
        "langgraph",
        enabled=True,
        mechanism="langsmith-otel" if cloud else "otel provider only (no LANGSMITH_API_KEY)",
        cloud_sinks=["langsmith"] if cloud else [],
        content_capture="on (langsmith)" if cloud else "sparse",
    )


telemetry.guarded_init("langgraph", _init_telemetry)

from solutions.langgraph.handler import LangGraphHandler  # noqa: E402

app = create_adapter_app(LangGraphHandler(_config), _config)
