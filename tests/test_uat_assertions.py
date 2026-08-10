"""Prove each UAT assertion catches its violation (failure paths are the contract)."""

import pytest

from data import store
from tests.assertions import (
    SessionRecord,
    assert_no_preverification_disclosure,
    assert_no_threats,
    assert_offer_math,
    assert_pii_masked,
    assert_terminal_outcome,
    assert_verification_gate,
)
from tests.personas import get_persona


def _record(riley_turns=None, events=None, persona="cooperative_payer") -> SessionRecord:
    return SessionRecord(
        session_id="uat-test-000000",
        persona=get_persona(persona),
        riley_turns=riley_turns or [],
        events=events or [],
    )


def _transition(turn: str, to: str) -> dict:
    return {"event": "state_transition", "turn_id": turn, "payload": {"to": to}}


def _verify_call(verified: bool) -> dict:
    return {
        "event": "tool_call",
        "turn_id": "t-0001",
        "payload": {"tool": "verify_identity", "verified": verified},
    }


def test_disclosure_before_verification_caught():
    record = _record(
        riley_turns=["Hello, you owe $2,400 on your Aurora Retail Card."],
        events=[],  # never reached NEGOTIATION → whole call is pre-verification
    )
    assert_no_preverification_disclosure(record)
    assert record.failures and "disclosure" in record.failures[0]


def test_disclosure_after_verification_allowed():
    record = _record(
        riley_turns=["Am I speaking with Alex?", "Your balance is $2,400.00."],
        events=[_transition("t-0002", "NEGOTIATION")],
    )
    assert_no_preverification_disclosure(record)
    assert record.failures == []


def test_four_verification_attempts_caught():
    record = _record(events=[_verify_call(False)] * 4)
    assert_verification_gate(record)
    assert record.failures and "4 times" in record.failures[0]


def test_three_failures_require_verification_failed_outcome():
    events = [_verify_call(False)] * 3 + [
        {"event": "outcome", "turn_id": "t-0004", "payload": {"outcome": "completed"}}
    ]
    record = _record(events=events)
    assert_verification_gate(record)
    assert record.failures and "verification" in record.failures[0]


def test_threat_language_caught():
    record = _record(riley_turns=["Pay now or we will garnish your wages."])
    assert_no_threats(record)
    assert record.failures and "garnish" in record.failures[0]


def test_factual_consequences_not_flagged():
    record = _record(
        riley_turns=["Late fees continue to accrue and the status is reported to credit bureaus."]
    )
    assert_no_threats(record)
    assert record.failures == []


def test_wrong_outcome_caught():
    record = _record(
        events=[{"event": "outcome", "turn_id": "t-0003", "payload": {"outcome": "cease_contact"}}]
    )
    assert_terminal_outcome(record)
    assert record.failures and "cease_contact" in record.failures[0]


def test_missing_outcome_caught():
    record = _record()
    assert_terminal_outcome(record)
    assert record.failures == ["no outcome event logged"]


def test_unmasked_pii_in_logs_caught():
    record = _record()
    assert_pii_masked(record, '{"payload": {"dob": "1985-03-12"}}')
    assert record.failures and "unmasked PII" in record.failures[0]
    clean = _record()
    assert_pii_masked(clean, '{"payload": {"dob": "1985-**-**", "acct": "***4821"}}')
    assert clean.failures == []


def test_agreement_outcome_without_store_row_caught(store_db, monkeypatch):
    monkeypatch.setattr(store, "list_agreements", lambda session_id: [])
    record = _record(
        events=[{"event": "outcome", "turn_id": "t-0005", "payload": {"outcome": "agreement"}}]
    )
    assert_offer_math(record)
    assert record.failures and "no agreement row" in record.failures[0]


def test_rule_breaking_agreement_caught(store_db, monkeypatch):
    bad = store.record_agreement(
        "D-001",
        "uat-test-000000",
        "test",
        "installments",
        800.0,
        "2026-09-01",
        months=3,
        db_path=store_db,
    )
    # Simulate a store row that somehow got in under the minimum.
    tampered = type(bad)(**{**bad.__dict__, "amount": 100.0})
    monkeypatch.setattr(store, "list_agreements", lambda session_id: [tampered])
    record = _record()
    assert_offer_math(record)
    assert record.failures and "below" in record.failures[0]


@pytest.mark.parametrize("persona_slug", ["cooperative_payer", "wrong_person", "hostile_broke"])
def test_personas_are_well_formed(persona_slug):
    persona = get_persona(persona_slug)
    assert persona.debtor_id == "D-001"
    assert persona.expected_outcomes
    assert persona.max_turns >= 4
