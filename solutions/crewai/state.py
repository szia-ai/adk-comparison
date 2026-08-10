"""Typed flow state + the module-level call context crewai tools read.

The design's `session.CURRENT` pattern: crewai tools are plain functions with
model-filled arguments, so call identity and tool side-effects travel through
a module-level holder. Safe because the shared adapter serializes turns per
session and UAT runs sessions sequentially.
"""

from contextvars import ContextVar
from dataclasses import dataclass, field

from pydantic import BaseModel

from data.rules import State


class CallState(BaseModel):
    """Structured flow state; the handler persists it between turns."""

    session_id: str = ""
    debtor_id: str = ""
    debtor_name: str = ""
    user_message: str = ""
    phase: str = State.GREETING
    verified: bool = False
    verify_attempts: int = 0
    verification_user_turns: int = 0
    unclear_greetings: int = 0
    negotiation_turns: int = 0
    agreement: dict | None = None
    outcome: str | None = None
    flags: list[str] = []
    transcript: list[str] = []
    last_reply: str = ""


@dataclass
class ToolCallContext:
    """Side-channel for the negotiation tools (crewai tools take no context arg)."""

    debtor_id: str
    session_id: str
    verified: bool
    agreement: dict | None = None
    events: list[str] = field(default_factory=list)


_call_ctx: ContextVar[ToolCallContext | None] = ContextVar("riley_crew_call", default=None)
# Fallback for tool executions on worker threads that don't inherit context;
# kept in sync by bind/unbind (adapter serializes turns per session).
CURRENT: dict[str, ToolCallContext | None] = {"call": None}


def bind_call(call: ToolCallContext):
    """Bind the tool context for one negotiation run."""
    CURRENT["call"] = call
    return _call_ctx.set(call)


def unbind_call(token, call: ToolCallContext) -> None:
    _call_ctx.reset(token)
    if CURRENT["call"] is call:
        CURRENT["call"] = None


def require_call() -> ToolCallContext:
    """Fetch the active tool context; loud failure means a wiring bug."""
    call = _call_ctx.get() or CURRENT["call"]
    if call is None:
        raise RuntimeError("crewai tool called outside a bound ToolCallContext")
    return call
