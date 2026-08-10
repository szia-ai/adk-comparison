"""Agent registry + model-call logging for the pydantic-ai solution."""

import time
from typing import Any

from pydantic_ai import Agent

from shared.config import Config
from shared.logging import log_event
from solutions.pydantic_ai.agents import build_agents
from solutions.pydantic_ai.state import CallDeps

_agents: dict[str, Agent] = {}
_config: Config | None = None


def init_agents(config: Config) -> None:
    """Build the four state agents once per process (idempotent)."""
    global _config
    if not _agents:
        _agents.update(build_agents(config))
        _config = config


def get_agent(key: str) -> Agent:
    """Fetch a state agent; fails loudly if `init_agents` never ran."""
    if key not in _agents:
        raise RuntimeError(f"Agent {key!r} not initialized; call init_agents() at startup")
    return _agents[key]


async def run_state_agent(key: str, user_text: str, deps: CallDeps) -> Any:
    """Run one state agent with its own message history and log the model call.

    Args:
        key: greeting | verification | negotiation | closing.
        user_text: The debtor's utterance for this turn.
        deps: Session dependencies (state, channel, histories).

    Returns:
        The pydantic-ai run result (``.output`` carries the typed reply).
    """
    agent = get_agent(key)
    started = time.monotonic()
    result = await agent.run(user_text, deps=deps, message_history=deps.histories.get(key))
    deps.histories[key] = result.all_messages()

    usage = result.usage()
    model_name = None
    for message in reversed(result.all_messages()):
        name = getattr(message, "model_name", None)
        if name:
            model_name = name
            break
    default = _config.default_model if _config else None
    log_event(
        "model_call",
        {
            "model": model_name or default,
            "agent": key,
            "latency_ms": round((time.monotonic() - started) * 1000, 1),
            "input_tokens": getattr(usage, "input_tokens", None),
            "output_tokens": getattr(usage, "output_tokens", None),
            "requests": getattr(usage, "requests", None),
            "fallback": bool(model_name and default and default not in model_name),
        },
    )
    return result
