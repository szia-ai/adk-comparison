"""Typed workflow messages + the shared per-call state (MS Agent Framework).

Edges route on these dataclasses; the builder validates producer/consumer
types at build time — an illegal transition is a graph-construction error.
"""

from dataclasses import dataclass, field


@dataclass
class CallInput:
    """Starts the workflow (the call connected)."""

    debtor_id: str


@dataclass
class GreetingOutcome:
    """Right-party check result; routes to verification or closing."""

    confirmed: bool


@dataclass
class VerificationOutcome:
    """Identity check result; routes to negotiation or closing."""

    verified: bool


@dataclass
class NegotiationOutcome:
    """Terminal negotiation event; always routes to closing."""

    outcome: str
    goodbye: str | None = None


@dataclass
class CallSummary:
    """The workflow's yielded output: how the call ended + the final line."""

    outcome: str
    goodbye: str


@dataclass
class CallState:
    """Deterministic call state shared by all four executors (one per session)."""

    debtor_id: str
    session_id: str
    debtor_name: str
    phase: str = "GREETING"
    verified: bool = False
    verify_attempts: int = 0
    verification_user_turns: int = 0
    unclear_greetings: int = 0
    negotiation_turns: int = 0
    agreement: dict | None = None
    outcome: str | None = None
    flags: list[str] = field(default_factory=list)
    events: list[str] = field(default_factory=list)
    transcript: list[str] = field(default_factory=list)
