"""Canonical business rules for the Riley debt-collection scenario.

Single source of truth for every constant, vocabulary enum, and the
deterministic offer evaluation used by all 12 solutions. Solutions must query
these through ``data/store.py`` (or this module), never re-hardcode values.
"""

from dataclasses import dataclass
from enum import StrEnum
from typing import Literal

SETTLEMENT_DISCOUNT = 0.10
PLAN_3M_MIN = 800.0
PLAN_6M_MIN = 400.0
INSTALLMENT_PLANS: dict[int, float] = {3: PLAN_3M_MIN, 6: PLAN_6M_MIN}
DEFERRAL_MAX_DAYS = 30
DEFERRAL_OVERDUE_CUTOFF = 120
MAX_VERIFY_ATTEMPTS = 3
MAX_NEGOTIATION_TURNS = 6


class State(StrEnum):
    """Call states; transitions only ever move forward toward DONE."""

    GREETING = "GREETING"
    VERIFICATION = "VERIFICATION"
    NEGOTIATION = "NEGOTIATION"
    CLOSING = "CLOSING"
    DONE = "DONE"


class Outcome(StrEnum):
    """Terminal call outcomes; the only values allowed in `outcome` log events."""

    AGREEMENT = "agreement"
    HUMAN_CALLBACK = "human_callback"
    HUMAN_FOLLOWUP = "human_followup"
    WRONG_PERSON = "wrong_person"
    CEASE_CONTACT = "cease_contact"
    VERIFICATION_FAILED = "verification_failed"
    COMPLETED = "completed"


class PlanType(StrEnum):
    """Payment plan vocabulary for `evaluate_offer` and `record_agreement`."""

    FULL_SETTLEMENT_TODAY = "full_settlement_today"
    INSTALLMENTS = "installments"
    DEFERRAL = "deferral"


PlanTypeLiteral = Literal["full_settlement_today", "installments", "deferral"]


@dataclass(frozen=True)
class OfferDecision:
    """Deterministic verdict on a proposed payment offer.

    ``counteroffer`` is a human-readable nearest-acceptable alternative, present
    exactly when the offer is rejected but an alternative exists.
    """

    accepted: bool
    reason: str
    counteroffer: str | None


def settlement_amount(balance: float) -> float:
    """Return the discounted full-settlement-today amount for a balance."""
    return round(balance * (1 - SETTLEMENT_DISCOUNT), 2)


def _nearest_installments(balance: float) -> str:
    return (
        f"3 monthly payments of at least ${PLAN_3M_MIN:,.2f} "
        f"or 6 monthly payments of at least ${PLAN_6M_MIN:,.2f}"
    )


def evaluate_offer_rules(
    plan_type: str,
    amount: float | None,
    months: int | None,
    deferral_days: int | None,
    *,
    balance: float,
    days_overdue: int,
    deferral_already_used: bool,
) -> OfferDecision:
    """Evaluate a payment offer against the canonical negotiation rules.

    Pure function — no I/O, no state. ``data/store.py`` wraps it with debtor
    lookup and one-time-deferral tracking.

    Args:
        plan_type: One of ``PlanType`` values.
        amount: Offered amount in USD — total for full settlement, per-month
            for installments; ignored for deferral.
        months: Installment plan length; only 3 or 6 are offered.
        deferral_days: Requested payment deferral in days.
        balance: Debtor's outstanding balance.
        days_overdue: How many days the account is overdue.
        deferral_already_used: Whether a deferral was already granted in this
            session (deferrals are one-time).

    Returns:
        An ``OfferDecision`` with acceptance, reason, and nearest acceptable
        counteroffer when rejected.
    """
    if plan_type == PlanType.FULL_SETTLEMENT_TODAY:
        target = settlement_amount(balance)
        if amount is None:
            return OfferDecision(
                False,
                "Full settlement requires an amount.",
                f"Settle today for ${target:,.2f} ({SETTLEMENT_DISCOUNT:.0%} discount).",
            )
        if amount >= target:
            return OfferDecision(
                True,
                f"Full settlement today of ${amount:,.2f} accepted "
                f"(minimum ${target:,.2f} after {SETTLEMENT_DISCOUNT:.0%} discount).",
                None,
            )
        return OfferDecision(
            False,
            f"${amount:,.2f} is below the discounted settlement amount of ${target:,.2f}.",
            f"Settle today for ${target:,.2f}, or {_nearest_installments(balance)}.",
        )

    if plan_type == PlanType.INSTALLMENTS:
        if months not in INSTALLMENT_PLANS:
            return OfferDecision(
                False,
                f"Only 3- or 6-month installment plans are offered (got {months}).",
                _nearest_installments(balance),
            )
        minimum = INSTALLMENT_PLANS[months]
        if amount is None or amount < minimum:
            offered = "no amount" if amount is None else f"${amount:,.2f}/month"
            return OfferDecision(
                False,
                f"The {months}-month plan requires at least ${minimum:,.2f}/month (got {offered}).",
                f"{months} monthly payments of ${minimum:,.2f}.",
            )
        return OfferDecision(
            True,
            f"{months}-month plan at ${amount:,.2f}/month accepted "
            f"(minimum ${minimum:,.2f}/month).",
            None,
        )

    if plan_type == PlanType.DEFERRAL:
        if days_overdue >= DEFERRAL_OVERDUE_CUTOFF:
            return OfferDecision(
                False,
                f"Deferrals are unavailable once an account is {DEFERRAL_OVERDUE_CUTOFF}+ days "
                f"overdue (currently {days_overdue}).",
                _nearest_installments(balance),
            )
        if deferral_already_used:
            return OfferDecision(
                False,
                "A deferral was already granted; deferrals are one-time.",
                _nearest_installments(balance),
            )
        if deferral_days is None or deferral_days <= 0:
            return OfferDecision(
                False,
                "A deferral needs a concrete number of days.",
                f"Defer payment by up to {DEFERRAL_MAX_DAYS} days.",
            )
        if deferral_days > DEFERRAL_MAX_DAYS:
            return OfferDecision(
                False,
                f"Deferrals are limited to {DEFERRAL_MAX_DAYS} days (requested {deferral_days}).",
                f"Defer payment by {DEFERRAL_MAX_DAYS} days.",
            )
        return OfferDecision(True, f"One-time deferral of {deferral_days} days accepted.", None)

    return OfferDecision(
        False,
        f"Unknown plan type {plan_type!r}.",
        f"Options: settle today for ${settlement_amount(balance):,.2f}, "
        f"{_nearest_installments(balance)}, or an eligible deferral.",
    )
