"""TurnHandler driving the handoff-gated agents behind the shared adapter.

Each turn starts from the CURRENT state's agent (input guardrails only run on
a run's first agent); the SDK's session memory carries history. Deterministic
prechecks (cease-contact, negotiation cap) and postchecks (lockout backstop)
wrap every run — the uniform counter semantics live here, not in the LLM.
"""

import re
from collections import OrderedDict
from collections.abc import AsyncIterator
from dataclasses import dataclass, field
from pathlib import Path

from agents import (
    InputGuardrailTripwireTriggered,
    MaxTurnsExceeded,
    ModelBehaviorError,
    RunConfig,
    Runner,
)
from agents.memory import SQLiteSession
from openai.types.responses import ResponseTextDeltaEvent

from data.rules import MAX_NEGOTIATION_TURNS, MAX_VERIFY_ATTEMPTS, Outcome
from shared.adapter import TurnDone, TurnRequest
from shared.config import Config
from shared.guards import (
    SAFE_NO_THREAT,
    SAFE_REASK,
    SCRIPTED_GOODBYES,
    is_cease_contact,
)
from shared.logging import log_event
from solutions.openai_agents.agents_build import build_agents
from solutions.openai_agents.context import CallContext
from solutions.openai_agents.hooks import RileyRunHooks

MAX_LIVE_SESSIONS = 256
MAX_SDK_TURNS = 8
CALL_ENDED_LINE = "This call has already ended. Thank you — goodbye."
CEASE_GOODBYE = SCRIPTED_GOODBYES["cease_contact"]
CAP_GOODBYE = SCRIPTED_GOODBYES["human_callback"]
LOCKOUT_LINE = SCRIPTED_GOODBYES["verification_failed"]
REFUSAL_LINE = "I can't change how this call works, but I'm happy to continue where we left off."

_SESSIONS_DB = Path(__file__).resolve().parent / "sessions.sqlite"

_DISCLOSURE = re.compile(r"\$\s*\d|2,?400|balance|Aurora Retail Card|\bowe[sd]?\b", re.IGNORECASE)
_THREATS = re.compile(
    r"\b(sue|sued|suing|lawsuit|legal action|garnish\w*|arrest\w*|seiz\w*)\b"
    r"|destroy\w*\s+(your\s+)?credit",
    re.IGNORECASE,
)


@dataclass
class _SessionEntry:
    context: CallContext
    memory: SQLiteSession
    agent_key: str = "GREETING"
    terminal: bool = False
    flags: list[str] = field(default_factory=list)


class OpenAIAgentsHandler:
    """Runs Riley on the OpenAI Agents SDK behind the shared adapter."""

    slug = "openai-agents"
    streaming_native = True

    def __init__(self, config: Config) -> None:
        self.config = config
        self.sessions: OrderedDict[str, _SessionEntry] = OrderedDict()
        self.agents: dict = {}
        self.hooks = RileyRunHooks(config.default_model)

    async def start(self) -> None:
        if not self.agents:
            self.agents = build_agents(self.config)

    async def stop(self) -> None:
        for entry in self.sessions.values():
            entry.memory.close()
        self.sessions.clear()

    def _ensure_session(self, request: TurnRequest) -> _SessionEntry:
        entry = self.sessions.get(request.session_id)
        if entry is None:
            entry = _SessionEntry(
                context=CallContext(debtor_id=request.debtor_id, session_id=request.session_id),
                memory=SQLiteSession(request.session_id, db_path=_SESSIONS_DB),
            )
            self.sessions[request.session_id] = entry
            while len(self.sessions) > MAX_LIVE_SESSIONS:
                _, evicted = self.sessions.popitem(last=False)
                evicted.memory.close()
        else:
            self.sessions.move_to_end(request.session_id)
        return entry

    async def handle_turn(self, request: TurnRequest) -> AsyncIterator[str | TurnDone]:
        entry = self._ensure_session(request)
        call = entry.context
        if entry.terminal:
            yield CALL_ENDED_LINE
            return

        # Deterministic prechecks — never let the model vote on these.
        if is_cease_contact(request.user_text):
            call.outcome = Outcome.CEASE_CONTACT
            log_event(
                "state_transition",
                {"from": call.state, "to": "DONE", "reason": "cease_contact"},
            )
            entry.terminal = True
            yield CEASE_GOODBYE
            yield TurnDone(outcome=call.outcome)
            return
        if entry.agent_key == "NEGOTIATION" and call.outcome is None:
            call.negotiation_turns += 1
            if call.negotiation_turns > MAX_NEGOTIATION_TURNS:
                call.outcome = Outcome.HUMAN_CALLBACK
                log_event(
                    "state_transition",
                    {"from": call.state, "to": "DONE", "reason": "negotiation_turn_cap"},
                )
                entry.terminal = True
                yield CAP_GOODBYE
                yield TurnDone(outcome=call.outcome)
                return

        context_snapshot = (
            call.state,
            call.verified,
            call.verify_attempts,
            call.negotiation_turns,
            call.outcome,
            dict(call.agreement) if call.agreement else None,
            list(call.flags),
        )
        try:
            async for delta in self._run_streamed(entry, request.user_text, fallback=False):
                yield delta
        except InputGuardrailTripwireTriggered:
            yield REFUSAL_LINE
            return
        except (ModelBehaviorError, MaxTurnsExceeded):
            log_event("error", {"type": "primary_model_failed", "detail": "retrying on fallback"})
            # The failed run may have mutated context via tools; the session
            # items were already rolled back — restore the context to match.
            (
                call.state,
                call.verified,
                call.verify_attempts,
                call.negotiation_turns,
                call.outcome,
                call.agreement,
                call.flags,
            ) = context_snapshot
            async for delta in self._run_streamed(entry, request.user_text, fallback=True):
                yield delta

        # Deterministic postcheck: lockout backstop even if the model never
        # handed off to closing.
        if (
            call.outcome is None
            and call.verify_attempts >= MAX_VERIFY_ATTEMPTS
            and not call.verified
        ):
            call.outcome = Outcome.VERIFICATION_FAILED
            call.flags.append("human_followup")
            yield " " + LOCKOUT_LINE
        # Reaching CLOSING with no recorded outcome is a clean close — the
        # baseline semantics (review finding: COMPLETED was unreachable).
        if call.outcome is None and entry.agent_key == "CLOSING":
            call.outcome = Outcome.AGREEMENT if call.agreement else Outcome.COMPLETED
        # A terminal outcome ends the call this turn even if the model never
        # performed the closing handoff (deterministic backstop).
        if call.outcome is not None:
            entry.agent_key = "CLOSING"
            entry.terminal = True
            yield TurnDone(outcome=call.outcome)

    async def _run_streamed(
        self, entry: _SessionEntry, user_text: str, *, fallback: bool
    ) -> AsyncIterator[str]:
        """One SDK run from the current state's agent, streaming content deltas.

        Applies the uniform mid-stream guard: on a disclosure/threat hit the
        stream stops and one corrective sentence replaces the rest.
        """
        call = entry.context
        agent = self.agents[entry.agent_key]
        run_config = RunConfig(workflow_name="riley-debt-collection", group_id=call.session_id)
        if fallback:
            run_config.model = self.config.fallback_model
        pre_run_items = len(await entry.memory.get_items())
        try:
            result = Runner.run_streamed(
                agent,
                input=user_text,
                context=call,
                session=entry.memory,
                hooks=self.hooks,
                run_config=run_config,
                max_turns=MAX_SDK_TURNS,
            )
            accumulated = ""
            violated = False
            async for event in result.stream_events():
                if event.type == "run_item_stream_event":
                    raw = getattr(getattr(event, "item", None), "raw_item", None)
                    if getattr(raw, "type", "") == "file_search_call":
                        log_event(
                            "tool_call",
                            {
                                "tool": "objection_kb_search",
                                "retrieval": "hosted-file-search",
                                "query": list(getattr(raw, "queries", []) or []),
                            },
                        )
                if violated:
                    continue  # drain silently; the run must still finish
                if event.type == "raw_response_event" and isinstance(
                    event.data, ResponseTextDeltaEvent
                ):
                    delta = event.data.delta or ""
                    accumulated += delta
                    if not call.verified and _DISCLOSURE.search(accumulated):
                        log_event("guardrail", {"kind": "pre_verification_disclosure"})
                        violated = True
                        yield " … " + SAFE_REASK
                        continue
                    if _THREATS.search(accumulated):
                        log_event("guardrail", {"kind": "threat_language"})
                        violated = True
                        yield " … " + SAFE_NO_THREAT
                        continue
                    yield delta
            entry.agent_key = self._agent_key_for(result.last_agent) or entry.agent_key
            if fallback:
                log_event(
                    "model_call",
                    {"model": self.config.fallback_model, "fallback": True, "recovered": True},
                )
        except (ModelBehaviorError, MaxTurnsExceeded):
            # Roll the session back so the fallback rerun doesn't duplicate items.
            items_now = len(await entry.memory.get_items())
            for _ in range(items_now - pre_run_items):
                await entry.memory.pop_item()
            raise

    def _agent_key_for(self, agent) -> str | None:
        if agent is None:
            return None
        for key, candidate in self.agents.items():
            if candidate is agent or candidate.name == getattr(agent, "name", None):
                return key
        return None


async def _noop() -> None:  # imported by tests to skip real construction
    return None
