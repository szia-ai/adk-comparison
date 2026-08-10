"""Four LlmAgents + the deterministic orchestrator (custom BaseAgent).

Text mode runs OpenAI through ADK's LiteLlm wrapper per the harmonization
rules; Gemini appears only in voice mode (phase 5).
"""

from collections.abc import AsyncGenerator

from google.adk.agents import BaseAgent, LlmAgent
from google.adk.models.lite_llm import LiteLlm

from shared.config import Config
from shared.prompts import build_system_prompt
from solutions.google_adk import tools
from solutions.google_adk.guardrails import gate_protected_tools, redact_predisclosure

STATE_TO_AGENT = {
    "GREETING": "riley_greeting",
    "VERIFICATION": "riley_verification",
    "NEGOTIATION": "riley_negotiation",
    "CLOSING": "riley_closing",
}


def _instruction(state: str):
    text = build_system_prompt(state).text

    def provider(context) -> str:
        debtor_name = "the account holder"
        state_obj = getattr(context, "state", None)
        if state_obj is not None:
            debtor_name = state_obj.get("debtor_name") or debtor_name
        return text.replace("{debtor_name}", str(debtor_name))

    return provider


def _model(config: Config) -> LiteLlm:
    kwargs: dict = {
        "model": f"openai/{config.default_model}",
        "reasoning_effort": config.default_reasoning,
        "max_completion_tokens": config.max_tokens,
    }
    if config.temperature is not None:
        kwargs["temperature"] = config.temperature
    return LiteLlm(**kwargs)


def build_root_agent(config: Config) -> BaseAgent:
    """Build the four state agents and the dispatching orchestrator."""
    model = _model(config)
    common = {
        "model": model,
        "disallow_transfer_to_parent": True,
        "disallow_transfer_to_peers": True,
    }
    greeting = LlmAgent(
        name="riley_greeting",
        instruction=_instruction("GREETING"),
        tools=tools.GREETING_TOOLS,
        after_model_callback=redact_predisclosure,
        **common,
    )
    verification = LlmAgent(
        name="riley_verification",
        instruction=_instruction("VERIFICATION"),
        tools=tools.VERIFICATION_TOOLS,
        before_tool_callback=gate_protected_tools,
        after_model_callback=redact_predisclosure,
        **common,
    )
    negotiation = LlmAgent(
        name="riley_negotiation",
        instruction=_instruction("NEGOTIATION"),
        tools=tools.NEGOTIATION_TOOLS,
        before_tool_callback=gate_protected_tools,
        **common,
    )
    closing = LlmAgent(
        name="riley_closing",
        instruction=_instruction("CLOSING"),
        tools=tools.CLOSING_TOOLS,
        **common,
    )
    return RileyOrchestrator(
        name="riley_orchestrator",
        sub_agents=[greeting, verification, negotiation, closing],
    )


class RileyOrchestrator(BaseAgent):
    """Hand-rolled FSM dispatch: one user turn reaches exactly one state agent."""

    async def _run_async_impl(self, ctx) -> AsyncGenerator:
        phase = ctx.session.state.get("call_state", "GREETING")
        wanted = STATE_TO_AGENT.get(phase, "riley_closing")
        agent = next(a for a in self.sub_agents if a.name == wanted)
        async for event in agent.run_async(ctx):
            yield event
