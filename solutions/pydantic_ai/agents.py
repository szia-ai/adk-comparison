"""The four per-state pydantic-ai agents with typed decision outputs.

Model choice comes from ``shared/config.py`` (never hardcoded); the design's
fallback chain survives as a ``FallbackModel``. Structured outputs mean the
adapter streams turn-level deltas (see deviations.md).
"""

from typing import Literal

from pydantic import BaseModel, Field
from pydantic_ai import Agent
from pydantic_ai.models.fallback import FallbackModel
from pydantic_ai.settings import ModelSettings

from shared.config import Config
from shared.prompts import build_system_prompt
from solutions.pydantic_ai import tools
from solutions.pydantic_ai.state import CallDeps


class GreetingReply(BaseModel):
    """Greeting turn: what to say + who we reached."""

    say: str = Field(description="Riley's next spoken line")
    decision: Literal["confirmed", "wrong_person", "unclear", "cease_contact"]


class VerificationReply(BaseModel):
    """Verification turn: what to say; verification itself happens via the tool."""

    say: str = Field(description="Riley's next spoken line")


class NegotiationReply(BaseModel):
    """Negotiation turn: what to say + any deterministic signal the model saw."""

    say: str = Field(description="Riley's next spoken line")
    event: Literal["continue", "callback_requested", "cease_contact", "dispute"] = "continue"


def build_model(config: Config) -> FallbackModel:
    """Assemble the shared-default model with the design's larger fallback."""
    return FallbackModel(f"openai:{config.default_model}", f"openai:{config.fallback_model}")


def build_model_settings(config: Config) -> ModelSettings:
    """Map shared settings onto pydantic-ai model settings.

    ``temperature`` is only sent when configured (None means "not exposed");
    reasoning effort rides through the OpenAI-specific extra key.
    """
    settings: dict = {
        "max_tokens": config.max_tokens,
        "extra_body": {"reasoning": {"effort": config.default_reasoning}},
    }
    if config.temperature is not None:
        settings["temperature"] = config.temperature
    return settings  # type: ignore[return-value]


def build_agents(config: Config) -> dict[str, Agent]:
    """Create the four state agents with canonical prompts and scoped tools.

    Tool scoping is structural: the greeting and closing agents own no tools at
    all, verification only ``verify_identity``, and only the negotiation agent
    can ever see debt data — the graph makes early disclosure impossible.
    """
    model = build_model(config)
    settings = build_model_settings(config)

    greeting_agent = Agent(
        model,
        deps_type=CallDeps,
        output_type=GreetingReply,
        instructions=build_system_prompt("GREETING").text,
        model_settings=settings,
        retries=1,
    )
    verification_agent = Agent(
        model,
        deps_type=CallDeps,
        output_type=VerificationReply,
        instructions=build_system_prompt("VERIFICATION").text,
        tools=[tools.verify_identity],
        model_settings=settings,
        retries=1,
    )
    negotiation_agent = Agent(
        model,
        deps_type=CallDeps,
        output_type=NegotiationReply,
        instructions=build_system_prompt("NEGOTIATION").text,
        tools=[
            tools.get_account_summary,
            tools.evaluate_offer,
            tools.objection_kb_search,
            tools.record_agreement,
        ],
        model_settings=settings,
        retries=2,
    )
    closing_agent = Agent(
        model,
        deps_type=CallDeps,
        output_type=str,
        instructions=build_system_prompt("CLOSING").text,
        model_settings=settings,
        retries=1,
    )
    return {
        "greeting": greeting_agent,
        "verification": verification_agent,
        "negotiation": negotiation_agent,
        "closing": closing_agent,
    }
