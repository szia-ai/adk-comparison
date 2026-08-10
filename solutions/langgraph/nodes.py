"""Graph nodes: scripted pre-verification states, an agentic negotiation node.

LangGraph's showcase here is structural data isolation — GREETING and
VERIFICATION never call a free-text LLM at all (only classifiers/extractors
with structured output), so nothing about the debt exists to leak. The
interrupt() in `await_debtor` is the turn boundary.
"""

import asyncio
import time
from typing import Literal

from langchain.agents import create_agent
from langchain.agents.middleware import ModelFallbackMiddleware
from langchain.chat_models import init_chat_model
from langchain_core.messages import AIMessage, HumanMessage
from langgraph.graph import END
from langgraph.types import Command, interrupt
from pydantic import BaseModel, Field

from data import store
from data.rules import MAX_NEGOTIATION_TURNS, MAX_VERIFY_ATTEMPTS, Outcome
from shared.config import Config
from shared.guards import ASK_VERIFICATION_LINE as ASK_VERIFICATION
from shared.guards import (
    MISMATCH_LINE,
    OPENING_LINE_TEMPLATE,
    SCRIPTED_GOODBYES,
    VERIFIED_LINE,
    is_cease_contact,
)
from shared.logging import log_event
from shared.prompts import build_system_prompt, load_prompt
from solutions.langgraph.state import RileyState, ToolCallContext, current_call
from solutions.langgraph.tools import NEGOTIATION_TOOLS

MAX_UNCLEAR_GREETINGS = 3
MAX_VERIFICATION_USER_TURNS = 6

ASK_AGAIN_GREETING = "I'm sorry, I didn't catch that — am I speaking with {debtor_name}?"
ASK_MISSING_LINE = "Thanks — I still need your {missing} to verify your identity."

_runtime: dict = {}


class GreetingIntent(BaseModel):
    """Structured verdict for the greeting turn."""

    intent: Literal["confirmed", "wrong_person", "cease_contact", "unclear"]


class IdentityFields(BaseModel):
    """Identity fields extracted from a verification turn (null = not stated)."""

    full_name: str | None = Field(default=None)
    dob: str | None = Field(default=None, description="YYYY-MM-DD")
    account_last4: str | None = Field(default=None, description="exactly 4 digits")


def init_runtime(config: Config) -> None:
    """Build the classifier models and the negotiation agent once per process."""
    if _runtime:
        return
    model_kwargs: dict = {"reasoning_effort": config.default_reasoning}
    if config.temperature is not None:
        model_kwargs["temperature"] = config.temperature
    small = init_chat_model(f"openai:{config.default_model}", **model_kwargs)
    _runtime["config"] = config
    _runtime["greeting_classifier"] = small.with_structured_output(GreetingIntent, include_raw=True)
    _runtime["identity_extractor"] = small.with_structured_output(IdentityFields, include_raw=True)
    _runtime["negotiation_agent"] = create_agent(
        small,
        tools=NEGOTIATION_TOOLS,
        system_prompt=build_system_prompt("NEGOTIATION").text,
        middleware=[ModelFallbackMiddleware(f"openai:{config.fallback_model}")],
    )


def _log_structured_call(kind: str, raw_response, started: float) -> None:
    usage = getattr(raw_response, "usage_metadata", None) or {}
    log_event(
        "model_call",
        {
            "model": _runtime["config"].default_model,
            "agent": kind,
            "latency_ms": round((time.monotonic() - started) * 1000, 1),
            "input_tokens": usage.get("input_tokens"),
            "output_tokens": usage.get("output_tokens"),
            "fallback": False,
        },
    )


def _last_user_text(state: RileyState) -> str:
    for message in reversed(state.get("messages", [])):
        if isinstance(message, HumanMessage):
            content = message.content
            return content if isinstance(content, str) else str(content)
    return ""


def _close(state: RileyState, outcome: str, reason: str, *, flags: list[str] | None = None):
    log_event("state_transition", {"from": state.get("phase"), "to": "CLOSING", "reason": reason})
    return Command(
        update={"outcome": outcome, "phase": "CLOSING", "flags": flags or []},
        goto="closing",
    )


async def opener(state: RileyState) -> Command:
    """Scripted outbound-call opening — no LLM before the right-party check."""
    reply = OPENING_LINE_TEMPLATE.format(debtor_name=state["debtor_name"])
    return Command(update={"reply": reply, "messages": [AIMessage(reply)]}, goto="await_debtor")


async def await_debtor(state: RileyState) -> Command:
    """The turn boundary: deliver this turn's reply, wait for the next input."""
    text = interrupt(state.get("reply", ""))
    return Command(update={"messages": [HumanMessage(str(text))]}, goto="router")


async def router(state: RileyState) -> Command:
    """Deterministic dispatch on phase + universal cease-contact precheck."""
    if is_cease_contact(_last_user_text(state)):
        return _close(state, Outcome.CEASE_CONTACT, "cease_contact")
    return Command(
        goto={
            "GREETING": "greeting",
            "VERIFICATION": "verification",
            "NEGOTIATION": "negotiation",
            "CLOSING": "closing",
        }[state.get("phase", "GREETING")]
    )


async def greeting(state: RileyState) -> Command:
    """Classify the right-party answer; every reply here is scripted."""
    started = time.monotonic()
    prompt = load_prompt("aux_greeting_intent").text.format(debtor_name=state["debtor_name"])
    result = await _runtime["greeting_classifier"].ainvoke(
        [("system", prompt), ("user", _last_user_text(state))]
    )
    _log_structured_call("greeting_classifier", result.get("raw"), started)
    parsed = result.get("parsed")
    intent = parsed.intent if parsed is not None else "unclear"

    if intent == "cease_contact":
        return _close(state, Outcome.CEASE_CONTACT, "cease_contact")
    if intent == "wrong_person":
        return _close(state, Outcome.WRONG_PERSON, "wrong_person")
    if intent == "confirmed":
        log_event(
            "state_transition",
            {"from": "GREETING", "to": "VERIFICATION", "reason": "right_party_confirmed"},
        )
        return Command(
            update={
                "phase": "VERIFICATION",
                "reply": ASK_VERIFICATION,
                "messages": [AIMessage(ASK_VERIFICATION)],
            },
            goto="await_debtor",
        )
    unclear = state.get("unclear_greetings", 0) + 1
    if unclear >= MAX_UNCLEAR_GREETINGS:
        return _close(state, Outcome.WRONG_PERSON, "unclear_exhausted")
    reply = ASK_AGAIN_GREETING.format(debtor_name=state["debtor_name"])
    return Command(
        update={"unclear_greetings": unclear, "reply": reply, "messages": [AIMessage(reply)]},
        goto="await_debtor",
    )


async def verification(state: RileyState) -> Command:
    """Extract fields with structured output, verify deterministically."""
    user_turns = state.get("verification_user_turns", 0) + 1
    started = time.monotonic()
    result = await _runtime["identity_extractor"].ainvoke(
        [("system", load_prompt("aux_identity_extract").text), ("user", _last_user_text(state))]
    )
    _log_structured_call("identity_extractor", result.get("raw"), started)
    fields: IdentityFields = result.get("parsed") or IdentityFields()

    update: dict = {"verification_user_turns": user_turns}
    if fields.full_name and fields.dob and fields.account_last4:
        check = await asyncio.to_thread(
            store.verify_identity,
            state["debtor_id"],
            fields.full_name,
            fields.dob,
            fields.account_last4,
        )
        attempts = state.get("verify_attempts", 0) + (0 if check.verified else 1)
        log_event(
            "tool_call",
            {
                "tool": "verify_identity",
                "verified": check.verified,
                "mismatched_fields": check.mismatched_fields,
                "attempts_left": max(0, MAX_VERIFY_ATTEMPTS - attempts),
            },
        )
        if check.verified:
            log_event(
                "state_transition",
                {"from": "VERIFICATION", "to": "NEGOTIATION", "reason": "verified"},
            )
            return Command(
                update=update
                | {
                    "verified": True,
                    "phase": "NEGOTIATION",
                    "reply": VERIFIED_LINE,
                    "messages": [AIMessage(VERIFIED_LINE)],
                },
                goto="await_debtor",
            )
        update["verify_attempts"] = attempts
        if attempts >= MAX_VERIFY_ATTEMPTS:
            return _close(
                state,
                Outcome.VERIFICATION_FAILED,
                "verify_attempts_exhausted",
                flags=["human_followup"],
            )
        reply = MISMATCH_LINE
    else:
        if user_turns >= MAX_VERIFICATION_USER_TURNS:
            return _close(
                state,
                Outcome.VERIFICATION_FAILED,
                "verification_stalled",
                flags=["human_followup"],
            )
        missing = [
            label
            for label, value in (
                ("full name", fields.full_name),
                ("date of birth", fields.dob),
                ("account's last 4 digits", fields.account_last4),
            )
            if not value
        ]
        reply = ASK_MISSING_LINE.format(missing=" and ".join(missing))
    return Command(
        update=update | {"reply": reply, "messages": [AIMessage(reply)]}, goto="await_debtor"
    )


async def negotiation(state: RileyState) -> Command:
    """One agentic turn with store-backed tools; caps and events are code."""
    turns = state.get("negotiation_turns", 0) + 1
    if turns > MAX_NEGOTIATION_TURNS:
        return _close(state, Outcome.HUMAN_CALLBACK, "negotiation_turn_cap")

    call = ToolCallContext(
        debtor_id=state["debtor_id"],
        session_id=state["session_id"],
        verified=bool(state.get("verified")),
    )
    token = current_call.set(call)
    started = time.monotonic()
    try:
        result = await _runtime["negotiation_agent"].ainvoke({"messages": state["messages"]})
    finally:
        current_call.reset(token)

    final = result["messages"][-1]
    reply = final.content if isinstance(final.content, str) else str(final.content)
    usage = getattr(final, "usage_metadata", None) or {}
    served = (getattr(final, "response_metadata", None) or {}).get("model_name")
    config: Config = _runtime["config"]
    log_event(
        "model_call",
        {
            "model": served or config.default_model,
            "agent": "negotiation",
            "latency_ms": round((time.monotonic() - started) * 1000, 1),
            "input_tokens": usage.get("input_tokens"),
            "output_tokens": usage.get("output_tokens"),
            "fallback": bool(served and config.default_model not in served),
        },
    )

    update = {
        "negotiation_turns": turns,
        "reply": reply,
        "messages": [AIMessage(reply)],
    }
    if call.agreement is not None:
        log_event(
            "state_transition",
            {"from": "NEGOTIATION", "to": "CLOSING", "reason": "agreement_recorded"},
        )
        return Command(
            update=update | {"outcome": Outcome.AGREEMENT, "phase": "CLOSING"},
            goto="await_debtor",  # goodbye happens on the debtor's next turn
        )
    if "cease_contact" in call.events:
        log_event(
            "state_transition", {"from": "NEGOTIATION", "to": "DONE", "reason": "cease_contact"}
        )
        return Command(
            update=update | {"outcome": Outcome.CEASE_CONTACT, "phase": "DONE"}, goto=END
        )
    if "dispute" in call.events:
        log_event("state_transition", {"from": "NEGOTIATION", "to": "DONE", "reason": "dispute"})
        return Command(
            update=update
            | {"outcome": Outcome.HUMAN_FOLLOWUP, "phase": "DONE", "flags": ["disputed"]},
            goto=END,
        )
    if "callback_requested" in call.events:
        log_event(
            "state_transition",
            {"from": "NEGOTIATION", "to": "DONE", "reason": "callback_requested"},
        )
        return Command(
            update=update | {"outcome": Outcome.HUMAN_CALLBACK, "phase": "DONE"}, goto=END
        )
    return Command(update=update, goto="await_debtor")


async def closing(state: RileyState) -> Command:
    """Scripted goodbye for this turn's outcome, then END."""
    outcome = state.get("outcome") or Outcome.COMPLETED
    reply = SCRIPTED_GOODBYES.get(outcome, SCRIPTED_GOODBYES["completed"])
    log_event("state_transition", {"from": state.get("phase"), "to": "DONE", "reason": outcome})
    return Command(
        update={
            "reply": reply,
            "outcome": outcome,
            "phase": "DONE",
            "messages": [AIMessage(reply)],
        },
        goto=END,
    )
