"""Graph state and the per-invocation tool context for the langgraph solution."""

import operator
from contextvars import ContextVar
from dataclasses import dataclass, field
from typing import Annotated, TypedDict

from langgraph.graph.message import add_messages


class RileyState(TypedDict, total=False):
    """One call's graph state; checkpointed per thread (= session)."""

    messages: Annotated[list, add_messages]
    phase: str
    debtor_id: str
    session_id: str
    debtor_name: str
    verified: bool
    verify_attempts: int
    verification_user_turns: int
    negotiation_turns: int
    unclear_greetings: int
    outcome: str | None
    said_this_turn: bool
    flags: Annotated[list[str], operator.add]
    reply: str


@dataclass
class ToolCallContext:
    """What the negotiation tools need beyond their arguments.

    langchain @tool functions have fixed signatures the model fills; call
    identity and side-channel results travel through this contextvar instead.
    """

    debtor_id: str
    session_id: str
    verified: bool
    agreement: dict | None = None
    events: list[str] = field(default_factory=list)


current_call: ContextVar[ToolCallContext | None] = ContextVar("riley_lg_call", default=None)


def require_call() -> ToolCallContext:
    """Fetch the active tool context; loud failure means a wiring bug."""
    call = current_call.get()
    if call is None:
        raise RuntimeError("negotiation tool called outside a bound ToolCallContext")
    return call
