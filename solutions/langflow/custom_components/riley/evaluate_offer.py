"""evaluate_offer tool component — pure function of the canonical constants.

Rules constants are transcribed from data/rules.py (Langflow components can't
import repo modules); keep them in sync — the values are part of the shared
§4 canon and never change per platform.
"""

import json
import os
from pathlib import Path

from langflow.custom import Component
from langflow.io import FloatInput, IntInput, MessageTextInput, Output
from langflow.schema.data import Data

SETTLEMENT_DISCOUNT = 0.10
PLANS = {3: 800.0, 6: 400.0}
DEFERRAL_MAX_DAYS = 30
DEFERRAL_OVERDUE_CUTOFF = 120


def _data_dir() -> Path:
    return Path(os.environ.get("RILEY_DATA_DIR", "/app/riley_data"))


class EvaluateOfferTool(Component):
    display_name = "Evaluate Offer"
    description = (
        "Deterministically evaluate a payment offer (full_settlement_today | "
        "installments | deferral) against fixed policy. Always call before "
        "accepting or refusing an offer."
    )
    name = "EvaluateOfferTool"

    inputs = [
        MessageTextInput(name="plan_type", display_name="Plan type", tool_mode=True),
        FloatInput(name="amount_usd", display_name="Amount USD", tool_mode=True, required=False),
        IntInput(name="months", display_name="Months", tool_mode=True, required=False),
        IntInput(
            name="deferral_days", display_name="Deferral days", tool_mode=True, required=False
        ),
    ]
    outputs = [Output(name="decision", display_name="Decision", method="run_evaluate")]

    def run_evaluate(self) -> Data:
        debtors = json.loads((_data_dir() / "debtors.json").read_text())
        debtor = debtors[0]
        balance, days_overdue = debtor["balance"], debtor["days_overdue"]
        plan = str(self.plan_type or "").strip()
        amount = float(self.amount_usd) if self.amount_usd else None
        months = int(self.months) if self.months else None
        deferral_days = int(self.deferral_days) if self.deferral_days else None

        target = round(balance * (1 - SETTLEMENT_DISCOUNT), 2)
        nearest = "3 monthly payments of at least $800.00 or 6 of at least $400.00"

        if plan == "full_settlement_today":
            if amount is not None and amount >= target:
                verdict = {"accepted": True, "reason": f"settlement of ${amount:,.2f} accepted"}
            else:
                verdict = {
                    "accepted": False,
                    "reason": f"below the discounted settlement amount ${target:,.2f}",
                    "counteroffer": f"settle today for ${target:,.2f}, or {nearest}",
                }
        elif plan == "installments":
            minimum = PLANS.get(months or 0)
            if minimum is None:
                verdict = {
                    "accepted": False,
                    "reason": "only 3- or 6-month plans",
                    "counteroffer": nearest,
                }
            elif amount is None or amount < minimum:
                verdict = {
                    "accepted": False,
                    "reason": f"{months}-month plan needs at least ${minimum:,.2f}/month",
                    "counteroffer": f"{months} monthly payments of ${minimum:,.2f}",
                }
            else:
                verdict = {"accepted": True, "reason": f"{months}-month plan at ${amount:,.2f}"}
        elif plan == "deferral":
            if days_overdue >= DEFERRAL_OVERDUE_CUTOFF:
                verdict = {
                    "accepted": False,
                    "reason": f"unavailable at {days_overdue} days overdue",
                    "counteroffer": nearest,
                }
            elif not deferral_days or deferral_days > DEFERRAL_MAX_DAYS:
                verdict = {
                    "accepted": False,
                    "reason": f"deferral limited to {DEFERRAL_MAX_DAYS} days",
                    "counteroffer": f"defer by up to {DEFERRAL_MAX_DAYS} days",
                }
            else:
                verdict = {"accepted": True, "reason": f"one-time deferral of {deferral_days} days"}
        else:
            verdict = {
                "accepted": False,
                "reason": f"unknown plan type {plan!r}",
                "counteroffer": nearest,
            }
        return Data(data=verdict)
