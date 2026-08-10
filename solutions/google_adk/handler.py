"""TurnHandler: Runner.run_async per turn with SSE partial streaming."""

import time
from collections import OrderedDict
from collections.abc import AsyncIterator
from dataclasses import dataclass

from google.adk.agents.run_config import RunConfig, StreamingMode
from google.adk.runners import Runner
from google.adk.sessions import InMemorySessionService
from google.genai import types

from data import store
from data.rules import MAX_NEGOTIATION_TURNS, MAX_VERIFY_ATTEMPTS, Outcome
from shared.adapter import TurnDone, TurnRequest
from shared.config import Config
from shared.guards import SCRIPTED_GOODBYES, StreamGuard, is_cease_contact
from shared.logging import log_event

APP_NAME = "riley-collections"
USER_ID = "debtor"
MAX_TRACKED_SESSIONS = 512
CALL_ENDED_LINE = "This call has already ended. Thank you — goodbye."
LOCKOUT_LINE = SCRIPTED_GOODBYES["verification_failed"]


@dataclass
class _SessionMirror:
    created: bool = False
    negotiation_turns: int = 0
    terminal: bool = False


class GoogleAdkHandler:
    """Runs Riley on Google ADK behind the shared adapter."""

    slug = "google-adk"
    streaming_native = True

    def __init__(self, config: Config) -> None:
        self.config = config
        self.session_service = InMemorySessionService()
        self.runner: Runner | None = None
        self.sessions: OrderedDict[str, _SessionMirror] = OrderedDict()

    async def start(self) -> None:
        from solutions.google_adk.agent_build import build_root_agent

        self.runner = Runner(
            app_name=APP_NAME,
            agent=build_root_agent(self.config),
            session_service=self.session_service,
        )

    async def stop(self) -> None:
        self.sessions.clear()

    def _mirror(self, session_id: str) -> _SessionMirror:
        mirror = self.sessions.get(session_id)
        if mirror is None:
            mirror = _SessionMirror()
            self.sessions[session_id] = mirror
            while len(self.sessions) > MAX_TRACKED_SESSIONS:
                self.sessions.popitem(last=False)
        else:
            self.sessions.move_to_end(session_id)
        return mirror

    async def _session_state(self, session_id: str) -> dict:
        session = await self.session_service.get_session(
            app_name=APP_NAME, user_id=USER_ID, session_id=session_id
        )
        return dict(session.state) if session else {}

    async def handle_turn(self, request: TurnRequest) -> AsyncIterator[str | TurnDone]:
        mirror = self._mirror(request.session_id)
        if mirror.terminal:
            yield CALL_ENDED_LINE
            return

        if not mirror.created:
            existing = await self.session_service.get_session(
                app_name=APP_NAME, user_id=USER_ID, session_id=request.session_id
            )
            if existing is None:
                debtor_name = store.get_debtor_name(request.debtor_id)
                await self.session_service.create_session(
                    app_name=APP_NAME,
                    user_id=USER_ID,
                    session_id=request.session_id,
                    state={
                        "call_state": "GREETING",
                        "debtor_id": request.debtor_id,
                        "debtor_name": debtor_name,
                        "session_id": request.session_id,
                        "verified": False,
                        "verify_attempts": 0,
                    },
                )
            mirror.created = True

        if is_cease_contact(request.user_text):
            log_event(
                "state_transition",
                {"from": "?", "to": "DONE", "reason": "cease_contact"},
            )
            mirror.terminal = True
            yield SCRIPTED_GOODBYES["cease_contact"]
            yield TurnDone(outcome=str(Outcome.CEASE_CONTACT))
            return

        state_before = await self._session_state(request.session_id)
        if state_before.get("call_state") == "NEGOTIATION":
            mirror.negotiation_turns += 1
            if mirror.negotiation_turns > MAX_NEGOTIATION_TURNS:
                log_event(
                    "state_transition",
                    {"from": "NEGOTIATION", "to": "DONE", "reason": "negotiation_turn_cap"},
                )
                mirror.terminal = True
                yield SCRIPTED_GOODBYES["human_callback"]
                yield TurnDone(outcome=str(Outcome.HUMAN_CALLBACK))
                return

        # verify_identity can flip `verified` MID-turn; watch state deltas so
        # the same turn's now-legal reply isn't redacted (review finding #14).
        live = {"verified": bool(state_before.get("verified"))}
        guard = StreamGuard(verified=lambda: live["verified"])
        started = time.monotonic()
        usage = None
        async for event in self.runner.run_async(
            user_id=USER_ID,
            session_id=request.session_id,
            new_message=types.Content(role="user", parts=[types.Part(text=request.user_text)]),
            run_config=RunConfig(streaming_mode=StreamingMode.SSE),
        ):
            usage = getattr(event, "usage_metadata", None) or usage
            actions = getattr(event, "actions", None)
            delta = getattr(actions, "state_delta", None) if actions else None
            if delta and delta.get("verified"):
                live["verified"] = True
            content = getattr(event, "content", None)
            for part in getattr(content, "parts", None) or []:
                if getattr(part, "function_call", None) is not None:
                    continue
                text = getattr(part, "text", None)
                if text and getattr(event, "partial", False):
                    out = guard.scan(text)
                    if out is not None:
                        yield out
                elif text and not getattr(event, "partial", False) and guard.accumulated == "":
                    # Non-streamed final response (LiteLLM may skip partials).
                    out = guard.scan(text)
                    if out is not None:
                        yield out

        log_event(
            "model_call",
            {
                "model": self.config.default_model,
                "latency_ms": round((time.monotonic() - started) * 1000, 1),
                "input_tokens": getattr(usage, "prompt_token_count", None),
                "output_tokens": getattr(usage, "candidates_token_count", None),
                "fallback": False,
            },
        )

        state_after = await self._session_state(request.session_id)
        outcome = state_after.get("outcome")
        if (
            not outcome
            and not state_after.get("verified")
            and int(state_after.get("verify_attempts", 0)) >= MAX_VERIFY_ATTEMPTS
        ):
            outcome = str(Outcome.VERIFICATION_FAILED)
            yield " " + LOCKOUT_LINE
        if outcome:
            mirror.terminal = True
            yield TurnDone(outcome=str(outcome))
