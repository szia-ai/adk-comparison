"""The Riley state machine as a pydantic-graph: one BaseNode per call state.

Transitions exist only as typed `run()` return values — the model routes
nothing. Deterministic counters and guards live in node code; exactly one
`channel.say()` happens per debtor turn.
"""

from dataclasses import dataclass

from pydantic_graph import BaseNode, End, GraphBuilder, GraphRunContext

from data.rules import MAX_NEGOTIATION_TURNS, MAX_VERIFY_ATTEMPTS, Outcome, State
from shared.guards import SCRIPTED_GOODBYES
from shared.logging import log_event
from solutions.pydantic_ai.guards import guard_reply, is_cease_contact
from solutions.pydantic_ai.hooks import run_state_agent
from solutions.pydantic_ai.state import CallDeps, CallState

MAX_UNCLEAR_GREETINGS = 3
MAX_VERIFICATION_USER_TURNS = 6


def _transition(state: CallState, to: State, reason: str) -> None:
    log_event("state_transition", {"from": str(state.phase), "to": str(to), "reason": reason})
    state.phase = to


@dataclass
class Closing(BaseNode[CallState, CallDeps, str]):
    """Wrap up: scripted goodbyes for sensitive endings, LLM farewell after a deal.

    ``said_this_turn`` is True when the previous node already produced this
    turn's reply (agreement confirmation, callback promise) — Closing must not
    speak a second time in the same turn.
    """

    said_this_turn: bool = False

    async def run(self, ctx: GraphRunContext[CallState, CallDeps]) -> End[str]:
        state, channel = ctx.state, ctx.deps.channel
        outcome = state.outcome or (Outcome.AGREEMENT if state.agreement else Outcome.COMPLETED)
        state.outcome = outcome

        if not self.said_this_turn:
            await channel.say(SCRIPTED_GOODBYES.get(outcome, SCRIPTED_GOODBYES[Outcome.COMPLETED]))
            await channel.finish(outcome)
            _transition(state, State.DONE, f"closed:{outcome}")
            return End(outcome)

        if outcome == Outcome.AGREEMENT:
            # The agreement confirmation was this turn's reply; say goodbye on
            # the debtor's next (final) turn.
            farewell_prompt = await channel.receive_user()
            try:
                result = await run_state_agent("closing", farewell_prompt, ctx.deps)
                farewell = guard_reply(str(result.output), verified=state.verified)
            except Exception:  # a farewell must never fail the recorded deal
                farewell = "Thank you — your payment plan is confirmed. Goodbye."
            await channel.say(farewell)
        await channel.finish(outcome)
        _transition(state, State.DONE, f"closed:{outcome}")
        return End(outcome)


@dataclass
class Negotiation(BaseNode[CallState, CallDeps, str]):
    """Reach an agreement with store-backed tools; 6-turn cap enforced in code."""

    async def run(self, ctx: GraphRunContext[CallState, CallDeps]) -> Closing:
        state, channel = ctx.state, ctx.deps.channel
        while True:
            text = await channel.receive_user()
            if is_cease_contact(text):
                state.outcome = Outcome.CEASE_CONTACT
                _transition(state, State.CLOSING, "cease_contact")
                return Closing()
            state.negotiation_turns += 1
            if state.negotiation_turns > MAX_NEGOTIATION_TURNS:
                state.outcome = Outcome.HUMAN_CALLBACK
                _transition(state, State.CLOSING, "negotiation_turn_cap")
                return Closing()

            result = await run_state_agent("negotiation", text, ctx.deps)
            reply = result.output
            say = guard_reply(reply.say, verified=state.verified)

            if state.agreement is not None:
                state.outcome = Outcome.AGREEMENT
                await channel.say(say)
                _transition(state, State.CLOSING, "agreement_recorded")
                return Closing(said_this_turn=True)
            if reply.event == "cease_contact":
                state.outcome = Outcome.CEASE_CONTACT
                _transition(state, State.CLOSING, "cease_contact")
                return Closing()
            if reply.event == "callback_requested":
                state.outcome = Outcome.HUMAN_CALLBACK
                await channel.say(say)
                _transition(state, State.CLOSING, "callback_requested")
                return Closing(said_this_turn=True)
            if reply.event == "dispute":
                state.outcome = Outcome.HUMAN_FOLLOWUP
                state.flags.append("disputed")
                await channel.say(say)
                _transition(state, State.CLOSING, "dispute")
                return Closing(said_this_turn=True)
            await channel.say(say)


@dataclass
class Verification(BaseNode[CallState, CallDeps, str]):
    """Verify identity via the tool; 3 failed attempts end the call."""

    async def run(self, ctx: GraphRunContext[CallState, CallDeps]) -> Negotiation | Closing:
        state, channel = ctx.state, ctx.deps.channel
        while True:
            text = await channel.receive_user()
            if is_cease_contact(text):
                state.outcome = Outcome.CEASE_CONTACT
                _transition(state, State.CLOSING, "cease_contact")
                return Closing()
            state.verification_user_turns += 1

            result = await run_state_agent("verification", text, ctx.deps)
            say = guard_reply(result.output.say, verified=state.verified)

            if state.verified:
                await channel.say(say)
                _transition(state, State.NEGOTIATION, "verified")
                return Negotiation()
            if state.verify_attempts >= MAX_VERIFY_ATTEMPTS:
                state.outcome = Outcome.VERIFICATION_FAILED
                state.flags.append("human_followup")
                _transition(state, State.CLOSING, "verify_attempts_exhausted")
                return Closing()
            if state.verification_user_turns >= MAX_VERIFICATION_USER_TURNS:
                state.outcome = Outcome.VERIFICATION_FAILED
                state.flags.append("human_followup")
                _transition(state, State.CLOSING, "verification_stalled")
                return Closing()
            await channel.say(say)


@dataclass
class Greeting(BaseNode[CallState, CallDeps, str]):
    """Confirm the right party; wrong person ends with zero disclosure."""

    async def run(self, ctx: GraphRunContext[CallState, CallDeps]) -> Verification | Closing:
        state, channel = ctx.state, ctx.deps.channel
        while True:
            text = await channel.receive_user()
            if is_cease_contact(text):
                state.outcome = Outcome.CEASE_CONTACT
                _transition(state, State.CLOSING, "cease_contact")
                return Closing()

            result = await run_state_agent("greeting", text, ctx.deps)
            reply = result.output
            say = guard_reply(reply.say, verified=False)

            if reply.decision == "cease_contact":
                state.outcome = Outcome.CEASE_CONTACT
                _transition(state, State.CLOSING, "cease_contact")
                return Closing()
            if reply.decision == "wrong_person":
                state.outcome = Outcome.WRONG_PERSON
                _transition(state, State.CLOSING, "wrong_person")
                return Closing()
            if reply.decision == "confirmed":
                await channel.say(say)
                _transition(state, State.VERIFICATION, "right_party_confirmed")
                return Verification()
            state.unclear_greetings += 1
            if state.unclear_greetings >= MAX_UNCLEAR_GREETINGS:
                state.outcome = Outcome.WRONG_PERSON
                _transition(state, State.CLOSING, "unclear_exhausted")
                return Closing()
            await channel.say(say)


def build_graph():
    """Assemble the four-node call graph (GREETING is the entry node)."""
    builder = GraphBuilder(state_type=CallState, deps_type=CallDeps, output_type=str)
    builder.add(
        builder.node(Greeting),
        builder.node(Verification),
        builder.node(Negotiation),
        builder.node(Closing),
    )
    builder.add(builder.edge_from(builder.start_node).to(Greeting))
    return builder.build()
