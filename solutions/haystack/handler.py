"""TurnHandler for haystack: direct phase dispatch + streaming negotiation agent.

The design's ConditionalRouter pipeline is replaced by its own documented
fallback — dispatching to the per-state step from the handler — while the
haystack showcase pieces (Agent with state-mapped tools, exit_conditions,
FallbackChatGenerator, streaming_callback) stay fully in play.
"""

import asyncio
import time
from collections import OrderedDict
from collections.abc import AsyncIterator
from dataclasses import dataclass, field

from haystack.dataclasses import ChatMessage

from data import store
from data.rules import MAX_NEGOTIATION_TURNS, Outcome
from shared.adapter import TurnDone, TurnRequest
from shared.config import Config
from shared.guards import ASK_VERIFICATION_LINE as ASK_VERIFICATION
from shared.guards import (
    MISMATCH_LINE,
    OPENING_LINE_TEMPLATE,
    SCRIPTED_GOODBYES,
    VERIFIED_LINE,
    StreamGuard,
    guard_reply,
    is_cease_contact,
)
from shared.logging import log_event
from solutions.haystack import agents_build
from solutions.haystack.session import CallSession, StepResult, apply_transition
from solutions.haystack.tools import (
    NEGOTIATION_TOOLS,
    bind_turn_session,
    unbind_turn_session,
)

MAX_LIVE_SESSIONS = 256
CALL_ENDED_LINE = "This call has already ended. Thank you — goodbye."


@dataclass
class _SessionEntry:
    session: CallSession
    messages: list = field(default_factory=list)  # negotiation ChatMessage history
    opened: bool = False
    terminal: bool = False


class HaystackHandler:
    """Runs Riley on Haystack 3.0 behind the shared adapter."""

    slug = "haystack"
    streaming_native = True

    def __init__(self, config: Config) -> None:
        self.config = config
        self.sessions: OrderedDict[str, _SessionEntry] = OrderedDict()
        self.negotiation_agent = None

    async def start(self) -> None:
        self.negotiation_agent = agents_build.make_negotiation_agent(self.config, NEGOTIATION_TOOLS)

    async def stop(self) -> None:
        self.sessions.clear()

    async def _ensure_session(self, request: TurnRequest) -> _SessionEntry:
        entry = self.sessions.get(request.session_id)
        if entry is None:
            debtor_name = await asyncio.to_thread(store.get_debtor_name, request.debtor_id)
            entry = _SessionEntry(
                session=CallSession(
                    session_id=request.session_id,
                    debtor_id=request.debtor_id,
                    debtor_name=debtor_name,
                )
            )
            self.sessions[request.session_id] = entry
            while len(self.sessions) > MAX_LIVE_SESSIONS:
                self.sessions.popitem(last=False)
        else:
            self.sessions.move_to_end(request.session_id)
        return entry

    async def handle_turn(self, request: TurnRequest) -> AsyncIterator[str | TurnDone]:
        entry = await self._ensure_session(request)
        session = entry.session
        if entry.terminal:
            yield CALL_ENDED_LINE
            return

        if is_cease_contact(request.user_text):
            session.outcome = str(Outcome.CEASE_CONTACT)
            log_event(
                "state_transition",
                {"from": session.phase, "to": "DONE", "reason": "cease_contact"},
            )
            session.phase = "DONE"
            entry.terminal = True
            yield SCRIPTED_GOODBYES["cease_contact"]
            yield TurnDone(outcome=session.outcome)
            return

        if not entry.opened:
            entry.opened = True
            yield OPENING_LINE_TEMPLATE.format(debtor_name=session.debtor_name)
            return

        said = False
        if session.phase == "GREETING":
            intent = await agents_build.classify_intent(
                self.config, session.debtor_name, request.user_text
            )
            if intent == "unclear":
                session.unclear_greetings += 1
            apply_transition(session, StepResult(greeting_intent=intent))
            if session.phase == "VERIFICATION":
                said = True
                yield ASK_VERIFICATION
            elif session.phase == "GREETING":
                said = True
                yield f"I'm sorry, I didn't catch that — am I speaking with {session.debtor_name}?"
        elif session.phase == "VERIFICATION":
            session.verification_user_turns += 1
            fields = await agents_build.extract_identity(self.config, request.user_text)
            complete = all(fields.get(k) for k in ("full_name", "dob", "account_last4"))
            verify_result = None
            if complete:
                check = await asyncio.to_thread(
                    store.verify_identity,
                    session.debtor_id,
                    fields["full_name"],
                    fields["dob"],
                    fields["account_last4"],
                )
                verify_result = check.verified
                if not check.verified:
                    session.verify_attempts += 1
                log_event(
                    "tool_call",
                    {
                        "tool": "verify_identity",
                        "verified": check.verified,
                        "mismatched_fields": check.mismatched_fields,
                        "attempts_left": max(0, 3 - session.verify_attempts),
                    },
                )
            apply_transition(
                session,
                StepResult(verify_result=verify_result, identity_incomplete=not complete),
            )
            if session.phase == "NEGOTIATION":
                said = True
                yield VERIFIED_LINE
            elif session.phase == "VERIFICATION":
                said = True
                if complete:
                    yield MISMATCH_LINE
                else:
                    missing = [
                        label
                        for key, label in (
                            ("full_name", "full name"),
                            ("dob", "date of birth"),
                            ("account_last4", "account's last 4 digits"),
                        )
                        if not fields.get(key)
                    ]
                    needed = " and ".join(missing)
                    yield f"Thanks — I still need your {needed} to verify your identity."
        elif session.phase == "NEGOTIATION":
            session.negotiation_turns += 1
            if session.negotiation_turns > MAX_NEGOTIATION_TURNS:
                apply_transition(session, StepResult())
            else:
                async for delta in self._run_negotiation(entry, request.user_text):
                    said = True
                    yield delta
        else:
            apply_transition(session, StepResult())

        if session.phase == "DONE" and session.outcome:
            entry.terminal = True
            # A terminal turn where nothing was spoken yet (wrong person,
            # lockout, cap) gets the scripted goodbye; agent replies stand.
            if not said:
                yield SCRIPTED_GOODBYES.get(session.outcome, SCRIPTED_GOODBYES["completed"])
            yield TurnDone(outcome=session.outcome)

    async def _run_negotiation(self, entry: _SessionEntry, user_text: str) -> AsyncIterator[str]:
        """One negotiation Agent run with the streaming_callback → queue bridge."""
        session = entry.session
        session_state = {
            "debtor_id": session.debtor_id,
            "session_id": session.session_id,
            "verified": session.verified,
            "events": [],
        }
        entry.messages.append(ChatMessage.from_user(user_text))
        queue: asyncio.Queue[str | None] = asyncio.Queue()
        result_holder: dict = {}

        async def stream_callback(chunk) -> None:
            content = getattr(chunk, "content", None)
            if content:
                await queue.put(content)

        async def run() -> None:
            started = time.monotonic()
            token = bind_turn_session(session_state)
            try:
                result_holder["result"] = await self.negotiation_agent.run_async(
                    entry.messages, streaming_callback=stream_callback, session=session_state
                )
            except Exception as exc:
                result_holder["error"] = exc
            finally:
                unbind_turn_session(token)
                result_holder["latency_ms"] = round((time.monotonic() - started) * 1000, 1)
                await queue.put(None)

        task = asyncio.create_task(run(), name=f"haystack-nego-{session.session_id}")
        guard = StreamGuard(verified=session.verified)
        try:
            while True:
                item = await queue.get()
                if item is None:
                    break
                out = guard.scan(item)
                if out is not None:
                    yield out
        finally:
            await task

        if "error" in result_holder:
            raise RuntimeError(f"negotiation agent failed: {result_holder['error']!r}")

        result = result_holder.get("result") or {}
        replies = result.get("messages") or result.get("replies") or []
        final_text = ""
        for message in reversed(replies):
            text = getattr(message, "text", None)
            if text:
                final_text = text
                break
        if final_text:
            entry.messages.append(ChatMessage.from_assistant(final_text))
        if not guard.accumulated and final_text:
            yield guard_reply(final_text, verified=session.verified)

        log_event(
            "model_call",
            {
                "model": self.config.default_model,
                "agent": "negotiation",
                "latency_ms": result_holder.get("latency_ms"),
                "input_tokens": None,
                "output_tokens": None,
                "fallback": False,
            },
        )

        if session_state.get("agreement") is not None:
            session.agreement = session_state["agreement"]
        apply_transition(
            session,
            StepResult(
                negotiation_events=tuple(session_state.get("events", [])),
                agreement_recorded=session_state.get("agreement") is not None,
            ),
        )
