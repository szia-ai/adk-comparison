"""ASGI entrypoint: `make falcon-backend` serves this on port 8112."""

from shared.adapter import create_adapter_app
from shared.config import load_config
from solutions.falcon.handler import FalconProxyHandler

_config = load_config(require=("falcon_webhook_url",))


from shared import telemetry  # noqa: E402

telemetry.set_status(
    "falcon",
    enabled=False,
    mechanism="none — SaaS run drawer + MCP reads only",
)

app = create_adapter_app(FalconProxyHandler(_config), _config)
