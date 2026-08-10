"""The four state executors: typed edges route their outcome messages.

Every debtor turn enters through exactly one `ctx.request_info(...)` whose
payload is the previous reply — the shared handler maps that onto the HTTP
turn protocol.
"""

import asyncio

from agent_framework import Executor, WorkflowContext, handler, response_handler

from data import store
from data.rules import (
    MAX_NEGOTIATION_TURNS,
    MAX_VERIFY_ATTEMPTS,
    Outcome,
)
from shared.config import Config
from shared.guards import ASK_VERIFICATION_LINE as ASK_VERIFICATION
from shared.guards import (
    MISMATCH_LINE,
    OPENING_LINE_TEMPLATE,
    SCRIPTED_GOODBYES,
    VERIFIED_LINE,
    guard_reply,
)
from shared.logging import log_event
from solutions.agent_framework import agents_build
from solutions.agent_framework.domain import (
    CallInput,
    CallState,
    CallSummary,
    GreetingOutcome,
    NegotiationOutcome,
    VerificationOutcome,
)
from solutions.agent_framework.tools import make_negotiation_tools

MAX_UNCLEAR_GREETINGS = 3
MAX_VERIFICATION_USER_TURNS = 6


def _transition(state: CallState, to: str, reason: str) -> None:
    log_event("state_transition", {"from": state.phase, "to": to, "reason": reason})
    state.phase = to


class GreetingExecutor(Executor):
    """Right-party confirmation; wrong person routes to closing untouched."""

    def __init__(self, state: CallState, config: Config, **kwargs) -> None:
        super().__init__(**kwargs)
        self.state = state
        self.config = config

    @handler
    async def on_call(self, message: CallInput, ctx: WorkflowContext) -> None:
        opening = OPENING_LINE_TEMPLATE.format(debtor_name=self.state.debtor_name)
        self.state.transcript.append(f"Riley: {opening}")
        await ctx.request_info(request_data=opening, response_type=str)

    @response_handler
    async def on_reply(self, original: str, response: str, ctx: WorkflowContext) -> None:
        self.state.transcript.append(f"Debtor: {response}")
        intent = await agents_build.classify_intent(self.config, self.state.debtor_name, response)
        if intent == "cease_contact":
            self.state.outcome = str(Outcome.CEASE_CONTACT)
            _transition(self.state, "CLOSING", "cease_contact")
            await ctx.send_message(GreetingOutcome(confirmed=False))
            return
        if intent == "wrong_person":
            self.state.outcome = str(Outcome.WRONG_PERSON)
            _transition(self.state, "CLOSING", "wrong_person")
            await ctx.send_message(GreetingOutcome(confirmed=False))
            return
        if intent == "confirmed":
            _transition(self.state, "VERIFICATION", "right_party_confirmed")
            await ctx.send_message(GreetingOutcome(confirmed=True))
            return
        self.state.unclear_greetings += 1
        if self.state.unclear_greetings >= MAX_UNCLEAR_GREETINGS:
            self.state.outcome = str(Outcome.WRONG_PERSON)
            _transition(self.state, "CLOSING", "unclear_exhausted")
            await ctx.send_message(GreetingOutcome(confirmed=False))
            return
        reask = f"I'm sorry, I didn't catch that — am I speaking with {self.state.debtor_name}?"
        self.state.transcript.append(f"Riley: {reask}")
        await ctx.request_info(request_data=reask, response_type=str)


class VerificationExecutor(Executor):
    """Identity intake: LLM extracts fields, the store verifies, code counts."""

    def __init__(self, state: CallState, config: Config, **kwargs) -> None:
        super().__init__(**kwargs)
        self.state = state
        self.config = config

    @handler
    async def on_confirmed(self, message: GreetingOutcome, ctx: WorkflowContext) -> None:
        self.state.transcript.append(f"Riley: {ASK_VERIFICATION}")
        await ctx.request_info(request_data=ASK_VERIFICATION, response_type=str)

    @response_handler
    async def on_reply(self, original: str, response: str, ctx: WorkflowContext) -> None:
        state = self.state
        state.transcript.append(f"Debtor: {response}")
        state.verification_user_turns += 1
        fields = await agents_build.extract_identity(self.config, response)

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
                await ctx.send_message(VerificationOutcome(verified=True))
                return
            if state.verify_attempts >= MAX_VERIFY_ATTEMPTS:
                state.outcome = str(Outcome.VERIFICATION_FAILED)
                state.flags.append("human_followup")
                _transition(state, "CLOSING", "verify_attempts_exhausted")
                await ctx.send_message(VerificationOutcome(verified=False))
                return
            if state.verification_user_turns >= MAX_VERIFICATION_USER_TURNS:
                state.outcome = str(Outcome.VERIFICATION_FAILED)
                state.flags.append("human_followup")
                _transition(state, "CLOSING", "verification_stalled")
                await ctx.send_message(VerificationOutcome(verified=False))
                return
            reply = MISMATCH_LINE
        else:
            if state.verification_user_turns >= MAX_VERIFICATION_USER_TURNS:
                state.outcome = str(Outcome.VERIFICATION_FAILED)
                state.flags.append("human_followup")
                _transition(state, "CLOSING", "verification_stalled")
                await ctx.send_message(VerificationOutcome(verified=False))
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
            reply = f"Thanks — I still need your {' and '.join(missing)} to verify your identity."
        state.transcript.append(f"Riley: {reply}")
        await ctx.request_info(request_data=reply, response_type=str)


class NegotiationExecutor(Executor):
    """Agentic negotiation with store-backed tools; caps and events in code."""

    def __init__(self, state: CallState, config: Config, **kwargs) -> None:
        super().__init__(**kwargs)
        self.state = state
        self.config = config
        self.tools = make_negotiation_tools(state)

    @handler
    async def on_verified(self, message: VerificationOutcome, ctx: WorkflowContext) -> None:
        self.state.transcript.append(f"Riley: {VERIFIED_LINE}")
        await ctx.request_info(request_data=VERIFIED_LINE, response_type=str)

    @response_handler
    async def on_reply(self, original: str, response: str, ctx: WorkflowContext) -> None:
        state = self.state
        state.transcript.append(f"Debtor: {response}")
        state.negotiation_turns += 1
        if state.negotiation_turns > MAX_NEGOTIATION_TURNS:
            state.outcome = str(Outcome.HUMAN_CALLBACK)
            _transition(state, "CLOSING", "negotiation_turn_cap")
            await ctx.send_message(NegotiationOutcome(outcome=state.outcome))
            return

        reply = await agents_build.run_negotiation_agent(self.config, state.transcript, self.tools)
        reply = guard_reply(reply, verified=state.verified)
        state.transcript.append(f"Riley: {reply}")

        if state.agreement is not None:
            state.outcome = str(Outcome.AGREEMENT)
            _transition(state, "CLOSING", "agreement_recorded")
            await ctx.send_message(NegotiationOutcome(outcome=state.outcome, goodbye=reply))
            return
        for event, outcome in (
            ("cease_contact", Outcome.CEASE_CONTACT),
            ("dispute", Outcome.HUMAN_FOLLOWUP),
            ("callback_requested", Outcome.HUMAN_CALLBACK),
        ):
            if event in state.events:
                state.outcome = str(outcome)
                if event == "dispute":
                    state.flags.append("disputed")
                _transition(state, "CLOSING", event)
                await ctx.send_message(NegotiationOutcome(outcome=state.outcome, goodbye=reply))
                return
        await ctx.request_info(request_data=reply, response_type=str)


class ClosingExecutor(Executor):
    """Terminal: yields the CallSummary output with the final line."""

    def __init__(self, state: CallState, **kwargs) -> None:
        super().__init__(**kwargs)
        self.state = state

    async def _finish(self, ctx: WorkflowContext, goodbye: str | None) -> None:
        outcome = self.state.outcome or str(Outcome.COMPLETED)
        line = goodbye or SCRIPTED_GOODBYES.get(outcome, SCRIPTED_GOODBYES["completed"])
        self.state.transcript.append(f"Riley: {line}")
        log_event("state_transition", {"from": self.state.phase, "to": "DONE", "reason": outcome})
        self.state.phase = "DONE"
        await ctx.yield_output(CallSummary(outcome=outcome, goodbye=line))

    @handler
    async def on_greeting_end(self, message: GreetingOutcome, ctx: WorkflowContext) -> None:
        await self._finish(ctx, None)

    @handler
    async def on_verification_end(self, message: VerificationOutcome, ctx: WorkflowContext) -> None:
        await self._finish(ctx, None)

    @handler
    async def on_negotiation_end(self, message: NegotiationOutcome, ctx: WorkflowContext) -> None:
        # An agreement/callback reply already includes the model's confirmation;
        # append the scripted goodbye only when nothing was said this turn.
        await self._finish(ctx, message.goodbye)
