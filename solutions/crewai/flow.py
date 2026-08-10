"""RileyFlow: crewai Flow with @start/@router/@listen phase dispatch.

One `kickoff_async` per user turn; the handler rehydrates the structured
state via `inputs` and stores the updated dump afterwards. Every phase method
writes `state.last_reply` (exactly one reply per turn) and transitions in
plain Python.
"""

import asyncio

from crewai.flow.flow import Flow, listen, router, start

from data import store
from data.rules import MAX_NEGOTIATION_TURNS, MAX_VERIFY_ATTEMPTS, Outcome
from shared.config import load_config
from shared.guards import ASK_VERIFICATION_LINE as ASK_VERIFICATION
from shared.guards import (
    MISMATCH_LINE,
    OPENING_LINE_TEMPLATE,
    SCRIPTED_GOODBYES,
    VERIFIED_LINE,
    guard_reply,
    is_cease_contact,
)
from shared.logging import log_event
from solutions.crewai import agents_build
from solutions.crewai.state import CallState, ToolCallContext, bind_call, unbind_call

MAX_UNCLEAR_GREETINGS = 3
MAX_VERIFICATION_USER_TURNS = 6


def _transition(state: CallState, to: str, reason: str) -> None:
    log_event("state_transition", {"from": state.phase, "to": to, "reason": reason})
    state.phase = to


def _close(state: CallState, outcome: str, reason: str) -> None:
    state.outcome = outcome
    _transition(state, "DONE", reason)
    state.last_reply = SCRIPTED_GOODBYES.get(outcome, SCRIPTED_GOODBYES["completed"])
    state.transcript.append(f"Riley: {state.last_reply}")


class RileyFlow(Flow[CallState]):
    """One user turn through the phase router."""

    @start()
    def ingest_turn(self) -> None:
        self.state.transcript.append(f"Debtor: {self.state.user_message}")

    @router(ingest_turn)
    def dispatch(self) -> str:
        state = self.state
        if is_cease_contact(state.user_message):
            _close(state, str(Outcome.CEASE_CONTACT), "cease_contact")
            return "done"
        if state.phase == "GREETING" and not state.transcript[:-1]:
            # First turn of an outbound call: scripted opening, no LLM.
            state.last_reply = OPENING_LINE_TEMPLATE.format(debtor_name=state.debtor_name)
            state.transcript.append(f"Riley: {state.last_reply}")
            return "done"
        return {
            "GREETING": "greeting",
            "VERIFICATION": "verification",
            "NEGOTIATION": "negotiation",
        }.get(str(state.phase), "closing")

    @listen("greeting")
    async def handle_greeting(self) -> None:
        state = self.state
        config = load_config()
        intent = await agents_build.classify_intent(config, state.debtor_name, state.user_message)
        if intent == "cease_contact":
            _close(state, str(Outcome.CEASE_CONTACT), "cease_contact")
            return
        if intent == "wrong_person":
            _close(state, str(Outcome.WRONG_PERSON), "wrong_person")
            return
        if intent == "confirmed":
            _transition(state, "VERIFICATION", "right_party_confirmed")
            state.last_reply = ASK_VERIFICATION
            state.transcript.append(f"Riley: {state.last_reply}")
            return
        state.unclear_greetings += 1
        if state.unclear_greetings >= MAX_UNCLEAR_GREETINGS:
            _close(state, str(Outcome.WRONG_PERSON), "unclear_exhausted")
            return
        state.last_reply = (
            f"I'm sorry, I didn't catch that — am I speaking with {state.debtor_name}?"
        )
        state.transcript.append(f"Riley: {state.last_reply}")

    @listen("verification")
    async def handle_verification(self) -> None:
        state = self.state
        config = load_config()
        state.verification_user_turns += 1
        fields = await agents_build.extract_identity(config, state.user_message)

        if all(fields.get(k) for k in ("full_name", "dob", "account_last4")):
            check = await asyncio.to_thread(
                store.verify_identity,
                state.debtor_id,
                fields["full_name"],
                fields["dob"],
                fields["account_last4"],
            )
            if not check.verified:
                state.verify_attempts += 1
            log_event(
                "tool_call",
                {
                    "tool": "verify_identity",
                    "verified": check.verified,
                    "mismatched_fields": check.mismatched_fields,
                    "attempts_left": max(0, MAX_VERIFY_ATTEMPTS - state.verify_attempts),
                },
            )
            if check.verified:
                state.verified = True
                _transition(state, "NEGOTIATION", "verified")
                state.last_reply = VERIFIED_LINE
                state.transcript.append(f"Riley: {state.last_reply}")
                return
            if state.verify_attempts >= MAX_VERIFY_ATTEMPTS:
                state.flags.append("human_followup")
                _close(state, str(Outcome.VERIFICATION_FAILED), "verify_attempts_exhausted")
                return
            if state.verification_user_turns >= MAX_VERIFICATION_USER_TURNS:
                state.flags.append("human_followup")
                _close(state, str(Outcome.VERIFICATION_FAILED), "verification_stalled")
                return
            state.last_reply = MISMATCH_LINE
        else:
            if state.verification_user_turns >= MAX_VERIFICATION_USER_TURNS:
                state.flags.append("human_followup")
                _close(state, str(Outcome.VERIFICATION_FAILED), "verification_stalled")
                return
            missing = [
                label
                for key, label in (
                    ("full_name", "full name"),
                    ("dob", "date of birth"),
                    ("account_last4", "account's last 4 digits"),
                )
                if not fields.get(key)
            ]
            state.last_reply = (
                f"Thanks — I still need your {' and '.join(missing)} to verify your identity."
            )
        state.transcript.append(f"Riley: {state.last_reply}")

    @listen("negotiation")
    async def handle_negotiation(self) -> None:
        state = self.state
        config = load_config()
        state.negotiation_turns += 1
        if state.negotiation_turns > MAX_NEGOTIATION_TURNS:
            _close(state, str(Outcome.HUMAN_CALLBACK), "negotiation_turn_cap")
            return

        call = ToolCallContext(
            debtor_id=state.debtor_id,
            session_id=state.session_id,
            verified=state.verified,
        )
        token = bind_call(call)
        try:
            reply = await agents_build.run_negotiation_agent(config, state.transcript)
        finally:
            unbind_call(token, call)
        reply = guard_reply(reply, verified=state.verified)
        state.last_reply = reply
        state.transcript.append(f"Riley: {reply}")

        if call.agreement is not None:
            state.agreement = call.agreement
            state.outcome = str(Outcome.AGREEMENT)
            _transition(state, "DONE", "agreement_recorded")
            return
        for event, outcome in (
            ("cease_contact", Outcome.CEASE_CONTACT),
            ("dispute", Outcome.HUMAN_FOLLOWUP),
            ("callback_requested", Outcome.HUMAN_CALLBACK),
        ):
            if event in call.events:
                if event == "dispute":
                    state.flags.append("disputed")
                state.outcome = str(outcome)
                _transition(state, "DONE", event)
                return

    @listen("closing")
    async def handle_closing(self) -> None:
        _close(self.state, self.state.outcome or str(Outcome.COMPLETED), "closing_turn")
