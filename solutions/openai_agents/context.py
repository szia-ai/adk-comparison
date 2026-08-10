"""Typed run context — the source of truth for gating, not the LLM."""

from dataclasses import dataclass, field


@dataclass
class CallContext:
    """Per-call flags and counters; tools and handoff callbacks mutate it."""

    debtor_id: str
    session_id: str
    state: str = "GREETING"
    verified: bool = False
    verify_attempts: int = 0
    negotiation_turns: int = 0
    agreement: dict | None = None
    outcome: str | None = None
    flags: list[str] = field(default_factory=list)
