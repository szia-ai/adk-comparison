"""TurnHandler for strands: one Agent per session + deterministic wrappers.

The single agent runs the combined-prompt variant; PhaseGate enforces state
discipline at the tool boundary; the handler owns the uniform prechecks
(cease-contact, negotiation cap) and terminal handling.
"""

from collections import OrderedDict
from collections.abc import AsyncIterator
from dataclasses import dataclass

from strands import Agent
from strands.agent.conversation_manager import SlidingWindowConversationManager
from strands.models.openai import OpenAIModel

from data.rules import MAX_NEGOTIATION_TURNS, Outcome
from shared.adapter import TurnDone, TurnRequest
from shared.config import Config
from shared.guards import SCRIPTED_GOODBYES, StreamGuard, is_cease_contact
from shared.logging import log_event
from shared.prompts import build_system_prompt
from solutions.strands.gates import ModelCallLogger, PhaseGate, ToolErrorLogger
from solutions.strands.tools import ALL_TOOLS, ALLOWED_TOOLS

MAX_LIVE_SESSIONS = 256
CALL_ENDED_LINE = "This call has already ended. Thank you — goodbye."


@dataclass
class _SessionEntry:
    agent: Agent
    negotiation_turns: int = 0
    terminal: bool = False


class StrandsHandler:
    """Runs Riley on Strands Agents behind the shared adapter."""

    slug = "strands"
    streaming_native = True

    def __init__(self, config: Config) -> None:
        self.config = config
        self.sessions: OrderedDict[str, _SessionEntry] = OrderedDict()
        self.system_prompt = ""

    async def start(self) -> None:
        self.system_prompt = build_system_prompt(None).text

    async def stop(self) -> None:
        self.sessions.clear()

    def _build_agent(self, request: TurnRequest) -> Agent:
        params: dict = {"max_completion_tokens": self.config.max_tokens}
        if self.config.temperature is not None:
            params["temperature"] = self.config.temperature
        params["reasoning_effort"] = self.config.default_reasoning
        model = OpenAIModel(
            client_args={"api_key": self.config.openai_api_key},
            model_id=self.config.default_model,
            params=params,
        )
        agent = Agent(
            model=model,
            trace_attributes={
                "riley.session_id": request.session_id,
                "riley.solution": "strands",
            },
            tools=ALL_TOOLS,
            system_prompt=self.system_prompt,
            conversation_manager=SlidingWindowConversationManager(window_size=40),
            callback_handler=None,
            hooks=[
                PhaseGate(ALLOWED_TOOLS),
                ModelCallLogger(self.config.default_model),
                ToolErrorLogger(),
            ],
        )
        agent.state.set("phase", "GREETING")
        agent.state.set("debtor_id", request.debtor_id)
        agent.state.set("session_id", request.session_id)
        agent.state.set("verified", False)
        agent.state.set("verify_attempts", 0)
        return agent

    def _ensure_session(self, request: TurnRequest) -> _SessionEntry:
        entry = self.sessions.get(request.session_id)
        if entry is None:
            entry = _SessionEntry(agent=self._build_agent(request))
            self.sessions[request.session_id] = entry
            while len(self.sessions) > MAX_LIVE_SESSIONS:
                self.sessions.popitem(last=False)
        else:
            self.sessions.move_to_end(request.session_id)
        return entry

    async def handle_turn(self, request: TurnRequest) -> AsyncIterator[str | TurnDone]:
        entry = self._ensure_session(request)
        state = entry.agent.state
        if entry.terminal:
            yield CALL_ENDED_LINE
            return

        if is_cease_contact(request.user_text):
            state.set("outcome", str(Outcome.CEASE_CONTACT))
            log_event(
                "state_transition",
                {"from": state.get("phase"), "to": "DONE", "reason": "cease_contact"},
            )
            state.set("phase", "DONE")
            entry.terminal = True
            yield SCRIPTED_GOODBYES["cease_contact"]
            yield TurnDone(outcome=str(Outcome.CEASE_CONTACT))
            return

        if state.get("phase") == "NEGOTIATION":
            entry.negotiation_turns += 1
            if entry.negotiation_turns > MAX_NEGOTIATION_TURNS:
                state.set("outcome", str(Outcome.HUMAN_CALLBACK))
                log_event(
                    "state_transition",
                    {"from": "NEGOTIATION", "to": "DONE", "reason": "negotiation_turn_cap"},
                )
                state.set("phase", "DONE")
                entry.terminal = True
                yield SCRIPTED_GOODBYES["human_callback"]
                yield TurnDone(outcome=str(Outcome.HUMAN_CALLBACK))
                return

        # Live lookup: verify_identity can flip the flag MID-turn, after which
        # the same reply may legally state the balance (review finding #1).
        guard = StreamGuard(verified=lambda: bool(state.get("verified")))
        async for event in entry.agent.stream_async(request.user_text):
            data = event.get("data") if isinstance(event, dict) else None
            if isinstance(data, str) and data:
                out = guard.scan(data)
                if out is not None:
                    yield out

        outcome = state.get("outcome")
        if outcome:  # a tool set a terminal outcome — this turn's reply closed the call
            entry.terminal = True
            yield TurnDone(outcome=str(outcome))
