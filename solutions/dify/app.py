"""ASGI entrypoint: `make dify-backend` serves this on port 8110."""

from shared.adapter import create_adapter_app
from shared.config import load_config
from solutions.dify.handler import DifyProxyHandler

_config = load_config(require=("dify_api_base", "dify_api_key"))


from shared import telemetry  # noqa: E402

telemetry.set_status(
    "dify",
    enabled=True,
    mechanism="platform OTel via dify.env (ENABLE_OTEL — verify at 1.16)",
)

app = create_adapter_app(DifyProxyHandler(_config), _config)
