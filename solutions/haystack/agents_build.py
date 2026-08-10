"""LLM helpers for the haystack solution.

The negotiation Agent showcases haystack 3.0: state-mapped tools,
exit_conditions, FallbackChatGenerator, and a streaming_callback bridge.
Greeting/verification use bare generators with the shared aux prompts.
"""

import json
import re
import time

from haystack.components.agents import Agent
from haystack.components.generators.chat import FallbackChatGenerator, OpenAIChatGenerator
from haystack.dataclasses import ChatMessage

from shared.config import Config
from shared.logging import log_event
from shared.prompts import build_system_prompt, load_prompt

_INTENTS = ("confirmed", "wrong_person", "cease_contact", "unclear")
_JSON_BLOCK = re.compile(r"\{.*\}", re.DOTALL)


def _generation_kwargs(config: Config) -> dict:
    kwargs: dict = {
        "max_completion_tokens": config.max_tokens,
        "reasoning_effort": config.default_reasoning,
    }
    if config.temperature is not None:
        kwargs["temperature"] = config.temperature
    return kwargs


def make_generator(config: Config, model: str) -> OpenAIChatGenerator:
    """One OpenAI chat generator with the shared settings."""
    return OpenAIChatGenerator(model=model, generation_kwargs=_generation_kwargs(config))


def make_negotiation_agent(config: Config, tools: list) -> Agent:
    """The tool-looping negotiation Agent on a fallback generator chain."""
    chain = FallbackChatGenerator(
        chat_generators=[
            make_generator(config, config.default_model),
            make_generator(config, config.fallback_model),
        ]
    )
    return Agent(
        chat_generator=chain,
        tools=tools,
        system_prompt=build_system_prompt("NEGOTIATION").text,
        state_schema={"session": {"type": dict}},
        exit_conditions=["record_agreement", "request_human_followup", "log_cease_contact", "text"],
        max_agent_steps=8,
    )


async def _simple_call(config: Config, instructions: str, user_text: str, agent_name: str) -> str:
    generator = make_generator(config, config.default_model)
    started = time.monotonic()
    result = await generator.run_async(
        [ChatMessage.from_system(instructions), ChatMessage.from_user(user_text)]
    )
    reply = result["replies"][0]
    usage = (getattr(reply, "meta", None) or {}).get("usage") or {}
    log_event(
        "model_call",
        {
            "model": config.default_model,
            "agent": agent_name,
            "latency_ms": round((time.monotonic() - started) * 1000, 1),
            "input_tokens": usage.get("prompt_tokens"),
            "output_tokens": usage.get("completion_tokens"),
            "fallback": False,
        },
    )
    return reply.text or ""


async def classify_intent(config: Config, debtor_name: str, user_text: str) -> str:
    """Right-party classification; returns one of the four intent labels."""
    instructions = (
        load_prompt("aux_greeting_intent").text.format(debtor_name=debtor_name)
        + "\nAnswer with the label only."
    )
    text = (await _simple_call(config, instructions, user_text, "greeting_classifier")).lower()
    for intent in _INTENTS:
        if intent in text:
            return intent
    return "unclear"


async def extract_identity(config: Config, user_text: str) -> dict:
    """Extract identity fields as a dict with possibly-None values."""
    instructions = (
        load_prompt("aux_identity_extract").text
        + '\nAnswer ONLY with JSON: {"full_name": ..., "dob": ..., "account_last4": ...}'
    )
    text = await _simple_call(config, instructions, user_text, "identity_extractor")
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
