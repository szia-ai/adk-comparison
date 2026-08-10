"""Call state, dependencies, and the turn channel for the pydantic-ai solution.

The graph runs as one long-lived asyncio task per session; `TurnChannel`
bridges it to the turn-based adapter: nodes await the next debtor utterance on
the inbox and answer exactly once per turn on the outbox.
"""

import asyncio
from dataclasses import dataclass, field
from typing import Any

from data.rules import State

TURN_TIMEOUT_S = 150.0


@dataclass
class CallState:
    """Deterministic call state — counters live here, never in the LLM."""

    debtor_id: str
    session_id: str
    phase: State = State.GREETING
    verified: bool = False
    verify_attempts: int = 0
    negotiation_turns: int = 0
    unclear_greetings: int = 0
    verification_user_turns: int = 0
    flags: list[str] = field(default_factory=list)
    agreement: dict | None = None
    outcome: str | None = None


@dataclass(frozen=True)
class Say:
    """One assistant reply — exactly one per debtor turn."""

    text: str


@dataclass(frozen=True)
class Final:
    """Terminal marker pushed right after the last `Say` when the call ends."""

    outcome: str


class TurnChannel:
    """Queue pair connecting the adapter turn loop with the running graph."""

    def __init__(self) -> None:
        self.inbox: asyncio.Queue[str] = asyncio.Queue()
        self.outbox: asyncio.Queue[Say | Final] = asyncio.Queue()

    async def receive_user(self) -> str:
        """Block (across HTTP turns) until the debtor's next utterance."""
        return await self.inbox.get()

    async def say(self, text: str) -> None:
        """Send this turn's single assistant reply."""
        await self.outbox.put(Say(text))

    async def finish(self, outcome: str) -> None:
        """Mark the call finished; must directly follow the final `say`."""
        await self.outbox.put(Final(outcome))


@dataclass
class CallDeps:
    """Runtime dependencies handed to every node and tool via RunContext."""

    state: CallState
    channel: TurnChannel
    debtor_name: str
    # Per-agent message histories (pydantic-ai ModelMessage lists); keeping
    # them per state-agent preserves each agent's own conversational context.
    histories: dict[str, list[Any]] = field(default_factory=dict)
