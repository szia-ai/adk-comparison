"""ASGI entrypoint: `make n8n-backend` serves this on port 8109.

Fails at startup (not per request) when N8N_CHAT_WEBHOOK_URL is missing.
"""

from shared.adapter import create_adapter_app
from shared.config import load_config
from solutions.n8n.handler import N8nProxyHandler

_config = load_config(require=("n8n_chat_webhook_url",))


from shared import telemetry  # noqa: E402

telemetry.set_status(
    "n8n",
    enabled=True,
    mechanism="platform OTel via compose env (N8N_OTEL_*)",
)

app = create_adapter_app(N8nProxyHandler(_config), _config)
