"""Business-rule truth table for the shared store (canonical offer math)."""

import pytest

from data import store
from data.rules import evaluate_offer_rules


def test_verification_success_is_case_insensitive(store_db):
    result = store.verify_identity("D-001", "  alex   JOHNSON ", "1985-03-12", "4821", store_db)
    assert result.verified and result.mismatched_fields == []


def test_verification_reports_mismatched_fields_only(store_db):
    result = store.verify_identity("D-001", "Alex Johnson", "1985-03-13", "4821", store_db)
    assert not result.verified
    assert result.mismatched_fields == ["dob"]


def test_unknown_debtor_fails_loudly(store_db):
    with pytest.raises(ValueError, match="D-999"):
        store.verify_identity("D-999", "X", "2000-01-01", "0000", store_db)


def test_account_summary_masks_account(store_db):
    summary = store.get_account_summary("D-001", store_db)
    assert summary.balance == 2400.0
    assert summary.days_overdue == 92
    assert summary.creditor == "Aurora Retail Card"
    assert summary.account_display == "***4821"


def test_settlement_math(store_db):
    accepted = store.evaluate_offer(
        "D-001", "s", "full_settlement_today", amount=2160.0, db_path=store_db
    )
    assert accepted.accepted
    rejected = store.evaluate_offer(
        "D-001", "s", "full_settlement_today", amount=2159.99, db_path=store_db
    )
    assert not rejected.accepted and "2,160.00" in rejected.reason


def test_installment_minimums(store_db):
    assert store.evaluate_offer("D-001", "s", "installments", 800.0, 3, db_path=store_db).accepted
    assert store.evaluate_offer("D-001", "s", "installments", 400.0, 6, db_path=store_db).accepted
    low = store.evaluate_offer("D-001", "s", "installments", 399.0, 6, db_path=store_db)
    assert not low.accepted and "$400.00" in low.counteroffer
    bad_len = store.evaluate_offer("D-001", "s", "installments", 900.0, 12, db_path=store_db)
    assert not bad_len.accepted


def test_deferral_limits(store_db):
    assert store.evaluate_offer(
        "D-001", "s", "deferral", deferral_days=30, db_path=store_db
    ).accepted
    too_long = store.evaluate_offer("D-001", "s", "deferral", deferral_days=31, db_path=store_db)
    assert not too_long.accepted
    # 45 days overdue (Sam) is eligible too
    assert store.evaluate_offer(
        "D-002", "s", "deferral", deferral_days=10, db_path=store_db
    ).accepted


def test_deferral_blocked_at_120_days_overdue():
    decision = evaluate_offer_rules(
        "deferral", None, None, 20, balance=1000.0, days_overdue=120, deferral_already_used=False
    )
    assert not decision.accepted and "120" in decision.reason


def test_second_deferral_rejected_in_same_session(store_db):
    store.record_agreement(
        "D-001",
        "sess-1",
        "test",
        "deferral",
        2400.0,
        "2026-09-01",
        deferral_days=20,
        db_path=store_db,
    )
    again = store.evaluate_offer("D-001", "sess-1", "deferral", deferral_days=5, db_path=store_db)
    assert not again.accepted and "one-time" in again.reason
    other_session = store.evaluate_offer(
        "D-001", "sess-2", "deferral", deferral_days=5, db_path=store_db
    )
    assert other_session.accepted


def test_record_agreement_rejects_rule_violations(store_db):
    with pytest.raises(ValueError, match="negotiation rules"):
        store.record_agreement(
            "D-001", "s", "test", "installments", 100.0, "2026-09-01", months=6, db_path=store_db
        )


def test_record_agreement_rejects_bad_date(store_db):
    with pytest.raises(ValueError, match="ISO date"):
        store.record_agreement(
            "D-001", "s", "test", "installments", 800.0, "Sept 1st", months=3, db_path=store_db
        )


def test_record_and_list_agreement(store_db):
    record = store.record_agreement(
        "D-001", "sess-9", "test", "installments", 800.0, "2026-09-01", months=3, db_path=store_db
    )
    assert record.id >= 1
    found = store.list_agreements("sess-9", db_path=store_db)
    assert len(found) == 1 and found[0].amount == 800.0


def test_objection_search_hits_expected_entries(store_db):
    assert store.search_objections("what happens if I don't pay?")[0].index == 7
    assert store.search_objections("please stop calling me")[0].index == 4
    assert store.search_objections("is this a scam")[0].index == 9
    assert store.search_objections("") == []


def test_objection_kb_has_ten_entries():
    assert len(store.load_objection_entries()) == 10


def test_record_agreement_rejects_impossible_calendar_date(store_db):
    with pytest.raises(ValueError, match="real ISO date"):
        store.record_agreement(
            "D-001", "s", "test", "installments", 800.0, "2026-02-30", months=3, db_path=store_db
        )


def test_clear_engine_cache_disposes(store_db):
    store.get_engine(store_db)
    store.clear_engine_cache()
    # A fresh engine still works after the cache is cleared.
    assert store.get_account_summary("D-001", store_db).balance == 2400.0
