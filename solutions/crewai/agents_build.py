"""LLM helpers for the crewai flow (classify / extract / negotiate).

Module-level so tests can fake them. Escalation follows the design: any
exception (or empty output) on the shared default retries once on the larger
model, logged with fallback=True.
"""

import json
import re
import time

from crewai import LLM, Agent

from shared.config import Config
from shared.logging import log_event
from shared.prompts import build_system_prompt, load_prompt
from solutions.crewai.tools import NEGOTIATION_TOOLS

_INTENTS = ("confirmed", "wrong_person", "cease_contact", "unclear")
_JSON_BLOCK = re.compile(r"\{.*\}", re.DOTALL)


def _llm(config: Config, model: str) -> LLM:
    kwargs: dict = {"model": f"openai/{model}", "max_tokens": config.max_tokens}
    if config.temperature is not None:
        kwargs["temperature"] = config.temperature
    return LLM(**kwargs)


def _make_agent(config: Config, model: str, role: str, goal: str, tools: list | None) -> Agent:
    return Agent(
        role=role,
        goal=goal,
        backstory=load_prompt("system_base").text + "\n\n" + load_prompt("guardrails").text,
        llm=_llm(config, model),
        tools=tools or [],
        verbose=False,
        max_iter=6,
        max_retry_limit=1,
    )


async def _run(
    config: Config,
    role: str,
    goal: str,
    prompt: str,
    *,
    tools: list | None = None,
    agent_name: str = "riley",
) -> str:
    for model, is_fallback in (
        (config.default_model, False),
        (config.fallback_model, True),
    ):
        started = time.monotonic()
        try:
            agent = _make_agent(config, model, role, goal, tools)
            output = agent.kickoff(prompt)
            if hasattr(output, "__await__"):
                output = await output
            text = getattr(output, "raw", None) or str(output)
            if not text.strip():
                raise ValueError("empty model output")
            usage = getattr(output, "usage_metrics", None)
            log_event(
                "model_call",
                {
                    "model": model,
                    "agent": agent_name,
                    "latency_ms": round((time.monotonic() - started) * 1000, 1),
                    "input_tokens": getattr(usage, "prompt_tokens", None),
                    "output_tokens": getattr(usage, "completion_tokens", None),
                    "fallback": is_fallback,
                },
            )
            return text
        except Exception as exc:
            log_event("error", {"type": "model_call_failed", "model": model, "detail": str(exc)})
            if is_fallback:
                raise
    return ""  # unreachable


async def classify_intent(config: Config, debtor_name: str, user_text: str) -> str:
    """Right-party classification; returns one of the four intent labels."""
    goal = (
        load_prompt("aux_greeting_intent").text.format(debtor_name=debtor_name)
        + "\nAnswer with the label only."
    )
    text = (
        (
            await _run(
                config, "Call intent classifier", goal, user_text, agent_name="greeting_classifier"
            )
        )
        .strip()
        .lower()
    )
    for intent in _INTENTS:
        if intent in text:
            return intent
    return "unclear"


async def extract_identity(config: Config, user_text: str) -> dict:
    """Extract identity fields as a dict with possibly-None values."""
    goal = (
        load_prompt("aux_identity_extract").text
        + '\nAnswer ONLY with JSON: {"full_name": ..., "dob": ..., "account_last4": ...}'
    )
    text = await _run(
        config, "Identity field extractor", goal, user_text, agent_name="identity_extractor"
    )
    match = _JSON_BLOCK.search(text or "")
    if not match:
        return {"full_name": None, "dob": None, "account_last4": None}
    try:
        parsed = json.loads(match.group(0))
    except json.JSONDecodeError:
        return {"full_name": None, "dob": None, "account_last4": None}
    return {
        "full_name": parsed.get("full_name") or None,
        "dob": parsed.get("dob") or None,
        "account_last4": str(parsed.get("account_last4") or "") or None,
    }


async def run_negotiation_agent(config: Config, transcript: list[str]) -> str:
    """One negotiation turn with the store-backed tools; returns the reply text."""
    goal = build_system_prompt("NEGOTIATION").text
    prompt = "\n".join(transcript[-16:])
    return await _run(
        config,
        "Riley — negotiation",
        goal,
        prompt,
        tools=NEGOTIATION_TOOLS,
        agent_name="negotiation",
    )
