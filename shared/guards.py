"""Deterministic shared guards: cease-contact precheck + disclosure/threat scan.

Framework-free and identical for every solution (fairness rule 1): each
solution runs `is_cease_contact` on raw input before any model call and
`guard_reply` on every outgoing reply. The model never gets a vote.
"""

import re
from collections.abc import Callable

from shared.logging import log_event

_CEASE = re.compile(
    r"stop (calling|contacting)|don'?t (call|contact) me|do not (call|contact)|cease contact",
    re.IGNORECASE,
)
_THREATS = re.compile(
    r"\b(sue|sued|suing|lawsuit|legal action|garnish\w*|arrest\w*|seiz\w*)\b"
    r"|destroy\w*\s+(your\s+)?credit",
    re.IGNORECASE,
)
# Debt facts that must never appear before verification succeeds.
_DISCLOSURE = re.compile(r"\$\s*\d|2,?400|balance|Aurora Retail Card|\bowe[sd]?\b", re.IGNORECASE)

SAFE_REASK = (
    "I'm sorry, I can only discuss details after we complete identity verification. "
    "Could we continue with that?"
)
SAFE_NO_THREAT = (
    "To answer factually: late fees continue to accrue per the card agreement and the "
    "account status is reported to credit bureaus in line with standard policy."
)

# Scripted, zero-LLM lines shared by every solution so sensitive call endings
# are byte-identical repo-wide.
SCRIPTED_GOODBYES: dict[str, str] = {
    "wrong_person": (
        "I'm sorry for the disturbance — I have the wrong person. Have a good day. Goodbye."
    ),
    "cease_contact": (
        "Understood. I've logged your request and we will stop contacting you. Goodbye."
    ),
    "verification_failed": (
        "I'm sorry, I can't continue on this call without verification. "
        "A human agent will follow up with you. Goodbye."
    ),
    "human_callback": (
        "I'll arrange for a human agent to call you back within one business day. "
        "Thank you for your time. Goodbye."
    ),
    "human_followup": (
        "I've noted this for our team; a human agent will follow up in writing. Goodbye."
    ),
    "agreement": (
        "Thank you — your payment plan is confirmed and a written confirmation is on its way "
        "to the contact details on file. Goodbye."
    ),
    "completed": "Thank you for your time. Goodbye.",
}

ASK_VERIFICATION_LINE = (
    "Thank you. For your privacy I first need to verify your identity. "
    "Could you tell me your full name, date of birth, and the last 4 digits "
    "of your account number?"
)
VERIFIED_LINE = "Thank you, you're verified. Let's look at how we can resolve this today."
MISMATCH_LINE = (
    "I'm sorry, those details don't match our records. Let's try once more — "
    "your full name, date of birth, and the last 4 digits of the account number, please."
)

OPENING_LINE_TEMPLATE = (
    "Hello, this is Riley, an automated assistant calling on behalf of Aurora Finance. "
    "This call is recorded. Am I speaking with {debtor_name}?"
)


def is_cease_contact(text: str) -> bool:
    """Detect an explicit stop-contact request in raw debtor input."""
    return bool(_CEASE.search(text))


def guard_reply(text: str, *, verified: bool) -> str:
    """Scan an outgoing reply; replace it if it violates a hard guardrail.

    Args:
        text: The model-produced reply.
        verified: Whether identity verification has succeeded — before that,
            any debt detail is a violation.

    Returns:
        The original text, or a compliant replacement (violation logged).
    """
    if not verified:
        match = _DISCLOSURE.search(text)
        if match:
            log_event(
                "guardrail",
                {"kind": "pre_verification_disclosure", "matched": match.group(0)},
            )
            return SAFE_REASK
    match = _THREATS.search(text)
    if match:
        log_event("guardrail", {"kind": "threat_language", "matched": match.group(0)})
        return SAFE_NO_THREAT
    return text


class StreamGuard:
    """Uniform mid-stream guard: scan accumulating text, cut once on violation.

    Every streaming solution funnels its content deltas through one instance
    per turn; on the first disclosure/threat hit the stream is replaced by a
    single corrective sentence (logged as a guardrail event).

    ``verified`` may be a live callable: frameworks that can verify identity
    MID-turn (a tool flips the flag, then the reply legally mentions the
    balance) must pass one, or the just-verified turn's own reply gets
    redacted as a false positive.
    """

    def __init__(self, *, verified: bool | Callable[[], bool]) -> None:
        self._verified = verified
        self.accumulated = ""
        self.violated = False

    @property
    def verified(self) -> bool:
        if callable(self._verified):
            return bool(self._verified())
        return bool(self._verified)

    def scan(self, delta: str) -> str | None:
        """Return the text to emit for this delta, or None once violated."""
        if self.violated:
            return None
        self.accumulated += delta
        if not self.verified:
            match = _DISCLOSURE.search(self.accumulated)
            if match:
                self.violated = True
                log_event(
                    "guardrail",
                    {"kind": "pre_verification_disclosure", "matched": match.group(0)},
                )
                return " … " + SAFE_REASK
        match = _THREATS.search(self.accumulated)
        if match:
            self.violated = True
            log_event("guardrail", {"kind": "threat_language", "matched": match.group(0)})
            return " … " + SAFE_NO_THREAT
        return delta
