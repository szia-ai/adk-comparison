"""TurnHandler for crewai: one Flow kickoff per user turn, handler-held state."""

import asyncio
from collections import OrderedDict
from collections.abc import AsyncIterator
from dataclasses import dataclass

from data import store
from shared.adapter import TurnDone, TurnRequest
from shared.config import Config

MAX_LIVE_SESSIONS = 512
CALL_ENDED_LINE = "This call has already ended. Thank you — goodbye."


@dataclass
class _SessionEntry:
    state_dump: dict
    terminal: bool = False


class CrewAIHandler:
    """Runs Riley on crewai Flows behind the shared adapter."""

    slug = "crewai"
    streaming_native = False  # crewai kickoff returns whole replies

    def __init__(self, config: Config) -> None:
        self.config = config
        self.sessions: OrderedDict[str, _SessionEntry] = OrderedDict()

    async def start(self) -> None:
        return None

    async def stop(self) -> None:
        self.sessions.clear()

    async def _ensure_session(self, request: TurnRequest) -> _SessionEntry:
        entry = self.sessions.get(request.session_id)
        if entry is None:
            debtor_name = await asyncio.to_thread(store.get_debtor_name, request.debtor_id)
            entry = _SessionEntry(
                state_dump={
                    "session_id": request.session_id,
                    "debtor_id": request.debtor_id,
                    "debtor_name": debtor_name,
                }
            )
            self.sessions[request.session_id] = entry
            while len(self.sessions) > MAX_LIVE_SESSIONS:
                self.sessions.popitem(last=False)
        else:
            self.sessions.move_to_end(request.session_id)
        return entry

    async def handle_turn(self, request: TurnRequest) -> AsyncIterator[str | TurnDone]:
        from solutions.crewai.flow import RileyFlow  # lazy: crewai import is heavy

        entry = await self._ensure_session(request)
        if entry.terminal:
            yield CALL_ENDED_LINE
            return

        flow = RileyFlow()
        inputs = {**entry.state_dump, "user_message": request.user_text, "last_reply": ""}
        await flow.kickoff_async(inputs=inputs)

        state = flow.state
        entry.state_dump = state.model_dump()
        if state.last_reply:
            yield state.last_reply
        if state.phase == "DONE" and state.outcome:
            entry.terminal = True
            yield TurnDone(outcome=str(state.outcome))
