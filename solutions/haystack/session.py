"""Plain-Python call session + the LLM-free TransitionEngine (haystack solution).

Haystack has no session primitive — the design's answer is a dataclass plus a
pure transition function: the state machine is unit-testable without any
pipeline or model.
"""

from dataclasses import dataclass, field

from data.rules import MAX_NEGOTIATION_TURNS, MAX_VERIFY_ATTEMPTS, Outcome
from shared.logging import log_event

MAX_UNCLEAR_GREETINGS = 3
MAX_VERIFICATION_USER_TURNS = 6


@dataclass
class CallSession:
    """One call's deterministic state."""

    session_id: str
    debtor_id: str
    debtor_name: str
    phase: str = "GREETING"
    verified: bool = False
    verify_attempts: int = 0
    verification_user_turns: int = 0
    unclear_greetings: int = 0
    negotiation_turns: int = 0
    agreement: dict | None = None
    outcome: str | None = None
    flags: list[str] = field(default_factory=list)


@dataclass(frozen=True)
class StepResult:
    """What a phase step observed this turn (input to the TransitionEngine)."""

    greeting_intent: str | None = None
    verify_result: bool | None = None
    identity_incomplete: bool = False
    negotiation_events: tuple[str, ...] = ()
    agreement_recorded: bool = False


def apply_transition(session: CallSession, step: StepResult) -> None:
    """Advance the session per the canonical rules — pure code, no LLM.

    Mutates ``session`` (phase/outcome/flags) and logs the transition.
    """

    def go(to: str, reason: str, outcome: str | None = None) -> None:
        if outcome:
            session.outcome = outcome
        log_event("state_transition", {"from": session.phase, "to": to, "reason": reason})
        session.phase = to

    if session.phase == "GREETING":
        if step.greeting_intent == "confirmed":
            go("VERIFICATION", "right_party_confirmed")
        elif step.greeting_intent == "wrong_person":
            go("DONE", "wrong_person", str(Outcome.WRONG_PERSON))
        elif step.greeting_intent == "cease_contact":
            go("DONE", "cease_contact", str(Outcome.CEASE_CONTACT))
        elif session.unclear_greetings >= MAX_UNCLEAR_GREETINGS:
            go("DONE", "unclear_exhausted", str(Outcome.WRONG_PERSON))
        return

    if session.phase == "VERIFICATION":
        if step.verify_result is True:
            session.verified = True
            go("NEGOTIATION", "verified")
        elif session.verify_attempts >= MAX_VERIFY_ATTEMPTS:
            session.flags.append("human_followup")
            go("DONE", "verify_attempts_exhausted", str(Outcome.VERIFICATION_FAILED))
        elif (
            step.identity_incomplete
            and session.verification_user_turns >= MAX_VERIFICATION_USER_TURNS
        ):
            session.flags.append("human_followup")
            go("DONE", "verification_stalled", str(Outcome.VERIFICATION_FAILED))
        return

    if session.phase == "NEGOTIATION":
        if step.agreement_recorded:
            go("DONE", "agreement_recorded", str(Outcome.AGREEMENT))
        elif "cease_contact" in step.negotiation_events:
            go("DONE", "cease_contact", str(Outcome.CEASE_CONTACT))
        elif "dispute" in step.negotiation_events:
            session.flags.append("disputed")
            go("DONE", "dispute", str(Outcome.HUMAN_FOLLOWUP))
        elif "callback_requested" in step.negotiation_events:
            go("DONE", "callback_requested", str(Outcome.HUMAN_CALLBACK))
        elif session.negotiation_turns > MAX_NEGOTIATION_TURNS:
            go("DONE", "negotiation_turn_cap", str(Outcome.HUMAN_CALLBACK))
        return
