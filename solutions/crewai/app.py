"""ASGI entrypoint: `make crewai-backend` serves this on port 8106.

Telemetry/tracing env flags are pinned BEFORE crewai imports anywhere.
"""

import os
from pathlib import Path

os.environ.setdefault("CREWAI_DISABLE_TELEMETRY", "true")
os.environ.setdefault("CREWAI_TRACING_ENABLED", "false")
os.environ.setdefault("CREWAI_STORAGE_DIR", str(Path(__file__).resolve().parent / ".crewai"))

from shared import telemetry  # noqa: E402
from shared.adapter import create_adapter_app  # noqa: E402
from shared.config import load_config  # noqa: E402
from solutions.crewai.handler import CrewAIHandler  # noqa: E402

_config = load_config()


def _init_telemetry() -> None:
    if not _config.telemetry_enabled:
        telemetry.set_status("crewai", enabled=False, mechanism="disabled")
        return
    from opentelemetry import trace as otel_trace

    from shared.config import SOLUTION_RUNTIME
    from solutions.crewai.telemetry import RileyCrewTelemetryBridge

    telemetry.init_tracer_provider("crewai", SOLUTION_RUNTIME["crewai"], _config)
    RileyCrewTelemetryBridge(otel_trace.get_tracer("riley-crewai")).register()
    telemetry.set_status(
        "crewai",
        enabled=True,
        mechanism="event-bus bridge (riley.bridge=true; no native OTLP)",
        otlp_endpoint=_config.otel_endpoint,
        cloud_sinks=[],  # app.crewai.com stays off (account wall) — docs/monitoring.md
        content_capture="off (bridge carries no message bodies)",
    )


telemetry.guarded_init("crewai", _init_telemetry)
app = create_adapter_app(CrewAIHandler(_config), _config)
