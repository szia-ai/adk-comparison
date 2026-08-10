"""LLM helpers for the MAF executors (classify / extract / negotiate).

Module-level functions so tests can fake them; each logs a model_call and
falls back to the larger model on any exception (logged with fallback=True).
"""

import json
import re
import time

from agent_framework import Agent
from agent_framework.openai import OpenAIChatClient

from shared.config import Config
from shared.logging import log_event
from shared.prompts import build_system_prompt, load_prompt

_INTENTS = ("confirmed", "wrong_person", "cease_contact", "unclear")
_JSON_BLOCK = re.compile(r"\{.*\}", re.DOTALL)


def _client(config: Config, model: str) -> OpenAIChatClient:
    return OpenAIChatClient(model=model, api_key=config.openai_api_key)


async def _run(config: Config, instructions: str, prompt: str, tools=None, agent_name="riley"):
    """Run one Agent call with fallback-on-exception; returns the response text."""
    for model, is_fallback in (
        (config.default_model, False),
        (config.fallback_model, True),
    ):
        started = time.monotonic()
        try:
            agent = Agent(
                client=_client(config, model),
                instructions=instructions,
                name=agent_name,
                tools=tools,
            )
            response = await agent.run(prompt)
            if not (response.text or "").strip():
                raise ValueError("empty model output")
            usage = getattr(response, "usage_details", None) or getattr(response, "usage", None)
            log_event(
                "model_call",
                {
                    "model": model,
                    "agent": agent_name,
                    "latency_ms": round((time.monotonic() - started) * 1000, 1),
                    "input_tokens": getattr(usage, "input_token_count", None),
                    "output_tokens": getattr(usage, "output_token_count", None),
                    "fallback": is_fallback,
                },
            )
            return response.text or ""
        except Exception as exc:
            log_event(
                "error",
                {"type": "model_call_failed", "model": model, "detail": str(exc)},
            )
            if is_fallback:
                raise
    return ""  # unreachable


async def classify_intent(config: Config, debtor_name: str, user_text: str) -> str:
    """Right-party classification; returns one of the four intent labels."""
    instructions = (
        load_prompt("aux_greeting_intent").text.format(debtor_name=debtor_name)
        + "\nAnswer with the label only."
    )
    text = (await _run(config, instructions, user_text, agent_name="greeting_classifier")).strip()
    lowered = text.lower()
    for intent in _INTENTS:
        if intent in lowered:
            return intent
    return "unclear"


async def extract_identity(config: Config, user_text: str) -> dict:
    """Extract identity fields as a dict with possibly-None values."""
    instructions = (
        load_prompt("aux_identity_extract").text
        + '\nAnswer ONLY with JSON: {"full_name": ..., "dob": ..., "account_last4": ...}'
    )
    text = await _run(config, instructions, user_text, agent_name="identity_extractor")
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


async def run_negotiation_agent(config: Config, transcript: list[str], tools: list) -> str:
    """One negotiation turn with the store-backed tools; returns the reply text."""
    instructions = build_system_prompt("NEGOTIATION").text
    prompt = "\n".join(transcript[-16:])
    return await _run(config, instructions, prompt, tools=tools, agent_name="negotiation")
