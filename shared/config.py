"""Shared configuration for every solution, adapter, and tool in the repo.

All model choices and runtime settings live here (loaded from ``.env``);
this module overrides every model ID named in the design docs.
"""

import os
from dataclasses import dataclass
from pathlib import Path
from typing import Literal

from dotenv import load_dotenv

REPO_ROOT = Path(__file__).resolve().parents[1]

SOLUTION_PORTS: dict[str, int] = {
    "pydantic-ai": 8101,
    "langgraph": 8102,
    "strands": 8103,
    "openai-agents": 8104,
    "google-adk": 8105,
    "crewai": 8106,
    "agent-framework": 8107,
    "haystack": 8108,
    "n8n": 8109,
    "dify": 8110,
    "langflow": 8111,
    "falcon": 8112,
}

SOLUTION_RUNTIME: dict[str, Literal["embedded", "proxied"]] = {
    slug: ("embedded" if port <= 8108 else "proxied") for slug, port in SOLUTION_PORTS.items()
}

VOICE_PORT_OFFSET = 100
DEFAULT_DEBTOR_ID = "D-001"

ReasoningEffort = Literal["minimal", "low", "medium", "high"]
_REASONING_VALUES: tuple[str, ...] = ("minimal", "low", "medium", "high")


def voice_port(slug: str) -> int:
    """Return the fixed voice-mode port for a solution (chat port + 100).

    Args:
        slug: Solution identifier, e.g. ``"openai-agents"``.

    Returns:
        The WebSocket voice port, e.g. 8204 for openai-agents.
    """
    if slug not in SOLUTION_PORTS:
        raise ValueError(
            f"Unknown solution slug {slug!r}; expected one of {sorted(SOLUTION_PORTS)}"
        )
    return SOLUTION_PORTS[slug] + VOICE_PORT_OFFSET


@dataclass(frozen=True)
class Config:
    """Immutable snapshot of every environment-driven setting.

    ``temperature`` is ``None`` when DEFAULT_TEMPERATURE is unset/empty, meaning
    "do not send a temperature parameter" (reasoning models may reject one);
    this is deliberately distinct from ``0.0``.
    """

    openai_api_key: str
    default_model: str
    default_reasoning: ReasoningEffort
    fallback_model: str
    judge_model: str
    temperature: float | None
    max_tokens: int
    kb_retrieval: Literal["vector", "keyword"]
    telemetry_enabled: bool
    otel_endpoint: str
    log_dir: Path
    store_db_path: Path
    anthropic_api_key: str | None
    google_api_key: str | None
    n8n_chat_webhook_url: str | None
    n8n_chat_auth_user: str | None
    n8n_chat_auth_password: str | None
    dify_api_base: str | None
    dify_api_key: str | None
    langflow_api_base: str | None
    langflow_api_key: str | None
    langflow_flow_id: str | None
    falcon_webhook_url: str | None
    falcon_token: str | None
    falcon_debtor_id: str
    logfire_token: str | None
    langsmith_api_key: str | None


def _optional(name: str) -> str | None:
    value = os.environ.get(name, "").strip()
    return value or None


def load_config(*, require: tuple[str, ...] = ()) -> Config:
    """Load and validate configuration from the environment (and ``.env``).

    Args:
        require: Extra ``Config`` field names that must be non-empty for the
            calling process (e.g. a proxied adapter passes
            ``("dify_api_base", "dify_api_key")`` so it fails at startup, not
            per request).

    Returns:
        A validated, frozen ``Config``.

    Raises:
        ValueError: If a required key is missing or a value is malformed;
            the message names the offending ``.env`` key.
    """
    load_dotenv(REPO_ROOT / ".env")

    openai_api_key = os.environ.get("OPENAI_API_KEY", "").strip()
    if not openai_api_key:
        raise ValueError("OPENAI_API_KEY is required; set it in .env (see .env.example)")

    default_reasoning = os.environ.get("DEFAULT_REASONING", "low").strip() or "low"
    if default_reasoning not in _REASONING_VALUES:
        raise ValueError(
            f"DEFAULT_REASONING={default_reasoning!r} invalid; expected one of {_REASONING_VALUES}"
        )

    raw_temperature = os.environ.get("DEFAULT_TEMPERATURE", "").strip()
    temperature: float | None = None
    if raw_temperature:
        temperature = float(raw_temperature)
        if not 0.0 <= temperature <= 2.0:
            raise ValueError(f"DEFAULT_TEMPERATURE={temperature} outside [0.0, 2.0]")

    telemetry_enabled = os.environ.get("TELEMETRY_ENABLED", "true").strip().lower() in (
        "true",
        "1",
        "yes",
    )
    otel_endpoint = (
        os.environ.get("OTEL_EXPORTER_OTLP_ENDPOINT", "").strip() or "http://localhost:4318"
    )

    kb_retrieval = os.environ.get("KB_RETRIEVAL", "vector").strip().lower() or "vector"
    if kb_retrieval not in ("vector", "keyword"):
        raise ValueError(f"KB_RETRIEVAL={kb_retrieval!r} invalid; expected 'vector' or 'keyword'")

    max_tokens = int(os.environ.get("DEFAULT_MAX_TOKENS", "1024").strip() or "1024")
    if max_tokens <= 0:
        raise ValueError(f"DEFAULT_MAX_TOKENS={max_tokens} must be positive")

    log_dir = os.environ.get("LOG_DIR", "logs").strip() or "logs"
    store_db_path = os.environ.get("STORE_DB_PATH", "data/riley.db").strip() or "data/riley.db"

    config = Config(
        openai_api_key=openai_api_key,
        default_model=os.environ.get("DEFAULT_MODEL", "gpt-5.4-mini").strip() or "gpt-5.4-mini",
        default_reasoning=default_reasoning,  # type: ignore[arg-type]
        fallback_model=os.environ.get("FALLBACK_MODEL", "gpt-5.4").strip() or "gpt-5.4",
        judge_model=os.environ.get("JUDGE_MODEL", "gpt-5.4").strip() or "gpt-5.4",
        temperature=temperature,
        max_tokens=max_tokens,
        kb_retrieval=kb_retrieval,  # type: ignore[arg-type]
        telemetry_enabled=telemetry_enabled,
        otel_endpoint=otel_endpoint,
        log_dir=REPO_ROOT / log_dir,
        store_db_path=REPO_ROOT / store_db_path,
        anthropic_api_key=_optional("ANTHROPIC_API_KEY"),
        google_api_key=_optional("GOOGLE_API_KEY"),
        n8n_chat_webhook_url=_optional("N8N_CHAT_WEBHOOK_URL"),
        n8n_chat_auth_user=_optional("N8N_CHAT_AUTH_USER"),
        n8n_chat_auth_password=_optional("N8N_CHAT_AUTH_PASSWORD"),
        dify_api_base=_optional("DIFY_API_BASE"),
        dify_api_key=_optional("DIFY_API_KEY"),
        langflow_api_base=_optional("LANGFLOW_API_BASE"),
        langflow_api_key=_optional("LANGFLOW_API_KEY"),
        langflow_flow_id=_optional("LANGFLOW_FLOW_ID"),
        falcon_webhook_url=_optional("FALCON_WEBHOOK_URL"),
        falcon_token=_optional("FALCON_TOKEN"),
        falcon_debtor_id=os.environ.get("FALCON_DEBTOR_ID", "alex-1").strip() or "alex-1",
        logfire_token=_optional("LOGFIRE_TOKEN"),
        langsmith_api_key=_optional("LANGSMITH_API_KEY"),
    )

    missing = [name for name in require if not getattr(config, name)]
    if missing:
        env_keys = ", ".join(name.upper() for name in missing)
        raise ValueError(f"Missing required settings for this process: set {env_keys} in .env")
    return config
