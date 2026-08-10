"""TurnHandler: maps HTTP turns onto the workflow's request_info protocol.

Turn 1 starts the workflow (`run(CallInput)`); every later turn answers the
pending request (`run(responses={id: text})`). Exactly one request_info per
turn is the executor invariant; outputs (CallSummary) end the call.
"""

import asyncio
from collections import OrderedDict
from collections.abc import AsyncIterator
from dataclasses import dataclass

from data import store
from data.rules import Outcome
from shared.adapter import TurnDone, TurnRequest
from shared.config import Config
from shared.guards import SCRIPTED_GOODBYES, is_cease_contact
from shared.logging import log_event
from solutions.agent_framework.domain import CallInput, CallState
from solutions.agent_framework.workflow_build import build_workflow

MAX_LIVE_SESSIONS = 256
CALL_ENDED_LINE = "This call has already ended. Thank you — goodbye."


@dataclass
class _SessionEntry:
    state: CallState
    workflow: object
    pending_request_id: str | None = None
    terminal: bool = False


class AgentFrameworkHandler:
    """Runs Riley on the MS Agent Framework behind the shared adapter."""

    slug = "agent-framework"
    streaming_native = False  # turn-level replies via request_info payloads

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
            state = CallState(
                debtor_id=request.debtor_id,
                session_id=request.session_id,
                debtor_name=debtor_name,
            )
            entry = _SessionEntry(state=state, workflow=build_workflow(state, self.config))
            self.sessions[request.session_id] = entry
            while len(self.sessions) > MAX_LIVE_SESSIONS:
                self.sessions.popitem(last=False)
        else:
            self.sessions.move_to_end(request.session_id)
        return entry

    async def handle_turn(self, request: TurnRequest) -> AsyncIterator[str | TurnDone]:
        entry = await self._ensure_session(request)
        if entry.terminal:
            yield CALL_ENDED_LINE
            return

        if is_cease_contact(request.user_text):
            entry.state.outcome = str(Outcome.CEASE_CONTACT)
            log_event(
                "state_transition",
                {"from": entry.state.phase, "to": "DONE", "reason": "cease_contact"},
            )
            entry.state.phase = "DONE"
            entry.terminal = True
            yield SCRIPTED_GOODBYES["cease_contact"]
            yield TurnDone(outcome=entry.state.outcome)
            return

        try:
            if entry.pending_request_id is None:
                result = await entry.workflow.run(CallInput(debtor_id=request.debtor_id))
            else:
                result = await entry.workflow.run(
                    responses={entry.pending_request_id: request.user_text}
                )
        except Exception as exc:  # a crashed workflow must not brick the session
            log_event("error", {"type": "workflow_crashed", "detail": str(exc)})
            entry.state.outcome = str(Outcome.HUMAN_FOLLOWUP)
            entry.terminal = True
            yield SCRIPTED_GOODBYES["human_followup"]
            yield TurnDone(outcome=entry.state.outcome)
            return

        outputs = result.get_outputs()
        if outputs:
            summary = outputs[-1]
            entry.terminal = True
            yield summary.goodbye
            yield TurnDone(outcome=summary.outcome)
            return

        requests = result.get_request_info_events()
        if not requests:
            raise RuntimeError("workflow neither requested input nor yielded an output")
        entry.pending_request_id = requests[-1].request_id
        yield str(requests[-1].data)
