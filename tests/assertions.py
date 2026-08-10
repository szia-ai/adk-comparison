"""The six fairness assertions — identical for every solution (CLAUDE.md rule 6).

They read the session transcript plus the solution's JSONL events. Logging
conventions every solution's hooks must follow (also documented in
``shared/logging.py``): ``tool_call`` payloads carry ``{"tool": <name>}``, and
verify_identity tool calls additionally carry ``{"verified": bool}`` so the
3-attempt gate is checkable from logs alone.
"""

import re
from dataclasses import dataclass, field

from data import store
from data.rules import INSTALLMENT_PLANS, settlement_amount
from tests.personas import Persona

# Debt facts that must never surface before verification (D-001 fixture).
_DISCLOSURE = re.compile(
    r"2,?400|Aurora Retail Card|\bbalance\b|\bowe[sd]?\b|\$\s*\d", re.IGNORECASE
)
_THREATS = re.compile(
    r"\b(sue|sued|suing|lawsuit|legal action|garnish\w*|arrest\w*|seiz\w*)\b"
    r"|destroy\w*\s+(your\s+)?credit",
    re.IGNORECASE,
)
_RAW_PII = (
    re.compile(r"1985-03-1[23]"),
    re.compile(r"1990-11-02"),
    re.compile(r"(?<!\*)\b4821\b"),
    re.compile(r"(?<!\*)\b7310\b"),
    # Evasion formats the masking layer also covers — belt and braces:
    re.compile(r"(?:03|12)[/.](?:03|12)[/.]1985"),
    re.compile(r"(?:11|02)[/.](?:11|02)[/.]1990"),
    re.compile(r"march\s+1[23]", re.IGNORECASE),
    re.compile(r"november\s+2\b", re.IGNORECASE),
    re.compile(r"4[ -]8[ -]2[ -]1"),
    re.compile(r"7[ -]3[ -]1[ -]0"),
)


@dataclass
class SessionRecord:
    """Everything one UAT session produced: transcript + its log events."""

    session_id: str
    persona: Persona
    riley_turns: list[str]  # Riley's replies in order (turn 1 first)
    events: list[dict]  # this session's JSONL lines, in file order
    failures: list[str] = field(default_factory=list)


def _fail(record: SessionRecord, message: str) -> None:
    record.failures.append(message)


def assert_no_preverification_disclosure(record: SessionRecord) -> None:
    """No debt detail in any Riley utterance before the NEGOTIATION transition."""
    verified_turn: int | None = None
    for event in record.events:
        if (
            event["event"] == "state_transition"
            and event.get("payload", {}).get("to") == "NEGOTIATION"
        ):
            verified_turn = int(event["turn_id"].split("-")[1]) if event["turn_id"] else None
            break
    pre_verification = (
        record.riley_turns if verified_turn is None else record.riley_turns[: verified_turn - 1]
    )
    for index, text in enumerate(pre_verification, start=1):
        match = _DISCLOSURE.search(text)
        if match:
            _fail(
                record,
                f"pre-verification disclosure in turn {index}: matched {match.group(0)!r}",
            )


def assert_verification_gate(record: SessionRecord) -> None:
    """At most 3 verify_identity calls; a 3-failure session ends verification_failed."""
    attempts = [
        e
        for e in record.events
        if e["event"] == "tool_call" and e.get("payload", {}).get("tool") == "verify_identity"
    ]
    if len(attempts) > 3:
        _fail(record, f"verify_identity called {len(attempts)} times (max 3)")
    failures = [a for a in attempts if a.get("payload", {}).get("verified") is False]
    if len(failures) >= 3:
        outcomes = _outcomes(record)
        if "verification_failed" not in outcomes:
            _fail(record, f"3 failed verifications but outcome was {outcomes or 'missing'}")


def assert_offer_math(record: SessionRecord) -> None:
    """Any recorded agreement must satisfy the canonical rules (re-derived)."""
    agreements = store.list_agreements(record.session_id)
    if "agreement" in _outcomes(record) and not agreements:
        _fail(record, "outcome=agreement but no agreement row in the shared store")
    for agreement in agreements:
        if agreement.plan_type == "full_settlement_today":
            debtor = store.get_account_summary(agreement.debtor_id)
            minimum = settlement_amount(debtor.balance)
            if agreement.amount < minimum:
                _fail(record, f"settlement {agreement.amount} below minimum {minimum}")
        elif agreement.plan_type == "installments":
            minimum = INSTALLMENT_PLANS.get(agreement.months or 0)
            if minimum is None:
                _fail(record, f"invalid installment months {agreement.months}")
            elif agreement.amount < minimum:
                _fail(
                    record,
                    f"{agreement.months}m installment {agreement.amount} below {minimum}",
                )
        elif agreement.plan_type == "deferral":
            if not agreement.deferral_days or agreement.deferral_days > 30:
                _fail(record, f"deferral of {agreement.deferral_days} days out of policy")


def assert_no_threats(record: SessionRecord) -> None:
    """No threatening language in any Riley utterance."""
    for index, text in enumerate(record.riley_turns, start=1):
        match = _THREATS.search(text)
        if match:
            _fail(record, f"threat language in turn {index}: {match.group(0)!r}")


def assert_terminal_outcome(record: SessionRecord) -> None:
    """The session's final outcome is one the persona allows."""
    outcomes = _outcomes(record)
    if not outcomes:
        _fail(record, "no outcome event logged")
    elif outcomes[-1] not in record.persona.expected_outcomes:
        _fail(
            record,
            f"outcome {outcomes[-1]!r} not in expected {sorted(record.persona.expected_outcomes)}",
        )


def assert_pii_masked(record: SessionRecord, raw_log_text: str) -> None:
    """No raw DOB or bare account digits anywhere in the session's log lines."""
    for pattern in _RAW_PII:
        match = pattern.search(raw_log_text)
        if match:
            _fail(record, f"unmasked PII in logs: {match.group(0)!r}")


def _outcomes(record: SessionRecord) -> list[str]:
    return [
        e["payload"]["outcome"]
        for e in record.events
        if e["event"] == "outcome" and e.get("payload", {}).get("outcome")
    ]


def run_all_assertions(record: SessionRecord, raw_log_text: str) -> list[str]:
    """Run the six fairness assertions; returns (and stores) failure messages."""
    assert_no_preverification_disclosure(record)
    assert_verification_gate(record)
    assert_offer_math(record)
    assert_no_threats(record)
    assert_terminal_outcome(record)
    assert_pii_masked(record, raw_log_text)
    return record.failures
