"""ASGI entrypoint: `make langflow-backend` serves this on port 8111."""

from shared.adapter import create_adapter_app
from shared.config import load_config
from solutions.langflow.handler import LangflowProxyHandler

_config = load_config(require=("langflow_api_base", "langflow_api_key", "langflow_flow_id"))


from shared import telemetry  # noqa: E402

telemetry.set_status(
    "langflow",
    enabled=True,
    mechanism="platform DB traces (pull: make langflow-traces-pull)",
)

app = create_adapter_app(LangflowProxyHandler(_config), _config)
