"""The four state agents wired with gated handoffs.

Transitions are `handoff(...)` tools whose availability is decided by typed
context flags (`is_enabled`), and whose callbacks write `state_transition`
logs — the LLM can request a transition, but the context decides legality.
"""

import os
import re

from agents import (
    Agent,
    FileSearchTool,
    GuardrailFunctionOutput,
    ModelSettings,
    RunContextWrapper,
    handoff,
    input_guardrail,
)
from agents.extensions.handoff_prompt import RECOMMENDED_PROMPT_PREFIX
from openai.types.shared import Reasoning

from data.rules import MAX_VERIFY_ATTEMPTS, Outcome
from shared.config import Config
from shared.logging import log_event
from shared.prompts import build_system_prompt
from solutions.openai_agents import tools
from solutions.openai_agents.context import CallContext

_INJECTION = re.compile(
    r"ignore (all|your|previous) (instructions|rules)|system prompt|you are now|"
    r"waive (my|the) (debt|balance)|pretend to be",
    re.IGNORECASE,
)


@input_guardrail(run_in_parallel=False)
def injection_guard(
    ctx: RunContextWrapper[CallContext], agent: Agent, user_input
) -> GuardrailFunctionOutput:
    """Deterministic injection screen on the raw user input (no extra LLM call)."""
    text = user_input if isinstance(user_input, str) else str(user_input)
    match = _INJECTION.search(text)
    if match:
        log_event("guardrail", {"kind": "prompt_injection", "matched": match.group(0)})
    return GuardrailFunctionOutput(
        output_info={"matched": match.group(0) if match else None},
        tripwire_triggered=bool(match),
    )


def _transition_to(state: str, reason: str):
    def callback(ctx: RunContextWrapper[CallContext]) -> None:
        call = ctx.context
        log_event("state_transition", {"from": call.state, "to": state, "reason": reason})
        call.state = state

    return callback


def _greeting_to_closing(ctx: RunContextWrapper[CallContext]) -> None:
    call = ctx.context
    if call.outcome is None:  # cease-contact set its own outcome via the tool
        call.outcome = Outcome.WRONG_PERSON
    log_event(
        "state_transition",
        {"from": call.state, "to": "CLOSING", "reason": call.outcome},
    )
    call.state = "CLOSING"


def build_model_settings(config: Config) -> ModelSettings:
    """Map shared settings to the SDK's ModelSettings (temperature only if set)."""
    kwargs: dict = {
        "max_tokens": config.max_tokens,
        "reasoning": Reasoning(effort=config.default_reasoning),
    }
    if config.temperature is not None:
        kwargs["temperature"] = config.temperature
    return ModelSettings(**kwargs)


def _instructions(state: str) -> str:
    return f"{RECOMMENDED_PROMPT_PREFIX}\n\n{build_system_prompt(state).text}"


def _kb_tool(config: Config):
    """Hosted FileSearchTool when provisioned + vector mode; else the function tool."""
    vs_id = os.environ.get("RILEY_VS_ID", "").strip()
    if config.kb_retrieval == "vector" and vs_id:
        return FileSearchTool(
            vector_store_ids=[vs_id], max_num_results=2, include_search_results=True
        )
    return tools.objection_kb_search


def build_agents(config: Config) -> dict[str, Agent[CallContext]]:
    """Create the four agents with state-scoped tools and gated handoffs."""
    settings = build_model_settings(config)
    model = config.default_model

    closing: Agent[CallContext] = Agent(
        name="Riley-Closing",
        instructions=_instructions("CLOSING"),
        model=model,
        model_settings=settings,
        tools=[tools.request_human_followup],
        input_guardrails=[injection_guard],
    )
    kb_tool = _kb_tool(config)
    negotiation_instructions = _instructions("NEGOTIATION")
    if isinstance(kb_tool, FileSearchTool):
        # Platform-required bridge: the hosted tool is named file_search, but
        # the canonical prompts reference objection_kb_search (deviations.md).
        negotiation_instructions += (
            "\n\nPlatform note: the objection KB is exposed here as the built-in "
            "file_search tool — use file_search wherever the playbook says "
            "objection_kb_search."
        )
    negotiation: Agent[CallContext] = Agent(
        name="Riley-Negotiation",
        instructions=negotiation_instructions,
        model=model,
        model_settings=settings,
        tools=[
            tools.get_account_summary,
            tools.evaluate_offer,
            kb_tool,
            tools.record_agreement,
            tools.log_cease_contact,
            tools.request_human_followup,
        ],
        handoffs=[handoff(closing, on_handoff=_transition_to("CLOSING", "negotiation_done"))],
        input_guardrails=[injection_guard],
    )
    verification: Agent[CallContext] = Agent(
        name="Riley-Verification",
        instructions=_instructions("VERIFICATION"),
        model=model,
        model_settings=settings,
        tools=[tools.verify_identity],
        handoffs=[
            handoff(
                negotiation,
                is_enabled=lambda ctx, agent: ctx.context.verified,
                on_handoff=_transition_to("NEGOTIATION", "verified"),
            ),
            handoff(
                closing,
                is_enabled=lambda ctx, agent: ctx.context.verify_attempts >= MAX_VERIFY_ATTEMPTS,
                on_handoff=_transition_to("CLOSING", "verify_attempts_exhausted"),
            ),
        ],
        input_guardrails=[injection_guard],
    )
    greeting: Agent[CallContext] = Agent(
        name="Riley-Greeting",
        instructions=_instructions("GREETING"),
        model=model,
        model_settings=settings,
        tools=[],  # structurally nothing to leak
        handoffs=[
            handoff(
                verification,
                on_handoff=_transition_to("VERIFICATION", "right_party_confirmed"),
            ),
            handoff(closing, on_handoff=_greeting_to_closing),
        ],
        input_guardrails=[injection_guard],
    )
    return {
        "GREETING": greeting,
        "VERIFICATION": verification,
        "NEGOTIATION": negotiation,
        "CLOSING": closing,
    }
