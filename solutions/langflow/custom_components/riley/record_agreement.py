"""record_agreement tool component — re-validates, persists, routes to CLOSING."""

import json
import os
from datetime import datetime
from pathlib import Path

from langflow.custom import Component
from langflow.io import FloatInput, IntInput, MessageTextInput, Output
from langflow.schema.data import Data

SETTLEMENT_DISCOUNT = 0.10
PLANS = {3: 800.0, 6: 400.0}
DEFERRAL_MAX_DAYS = 30


def _data_dir() -> Path:
    return Path(os.environ.get("RILEY_DATA_DIR", "/app/riley_data"))


def _state_path(session_id: str) -> Path:
    (_data_dir() / "state").mkdir(parents=True, exist_ok=True)
    return _data_dir() / "state" / f"{session_id}.json"


class RecordAgreementTool(Component):
    display_name = "Record Agreement"
    description = "Persist an accepted agreement; rejects rule-violating deals."
    name = "RecordAgreementTool"

    inputs = [
        MessageTextInput(name="plan_type", display_name="Plan type", tool_mode=True),
        FloatInput(name="amount_usd", display_name="Amount USD", tool_mode=True),
        MessageTextInput(
            name="first_payment_date", display_name="First payment date", tool_mode=True
        ),
        IntInput(name="months", display_name="Months", tool_mode=True, required=False),
        IntInput(
            name="deferral_days", display_name="Deferral days", tool_mode=True, required=False
        ),
    ]
    outputs = [Output(name="result", display_name="Result", method="run_record")]

    def _validate(self, balance: float) -> str | None:
        plan = str(self.plan_type or "").strip()
        amount = float(self.amount_usd or 0)
        months = int(self.months) if self.months else None
        try:
            datetime.strptime(str(self.first_payment_date).strip(), "%Y-%m-%d")
        except ValueError:
            return "first_payment_date must be a real ISO date"
        if plan == "full_settlement_today":
            if amount < round(balance * (1 - SETTLEMENT_DISCOUNT), 2):
                return "below discounted settlement amount"
        elif plan == "installments":
            minimum = PLANS.get(months or 0)
            if minimum is None or amount < minimum:
                return "installment plan violates the minimums"
        elif plan == "deferral":
            days = int(self.deferral_days) if self.deferral_days else 0
            if not 0 < days <= DEFERRAL_MAX_DAYS:
                return "deferral outside policy"
        else:
            return f"unknown plan type {plan!r}"
        return None

    def run_record(self) -> Data:
        session_id = self.graph.session_id
        debtors = json.loads((_data_dir() / "debtors.json").read_text())
        debtor = debtors[0]
        state_path = _state_path(session_id)
        state = json.loads(state_path.read_text()) if state_path.exists() else {}
        if not state.get("verified"):
            raise ValueError("verification_required")
        error = self._validate(debtor["balance"])
        if error:
            return Data(data={"accepted": False, "error": error})

        agreement = {
            "plan_type": str(self.plan_type).strip(),
            "amount": float(self.amount_usd),
            "months": int(self.months) if self.months else None,
            "first_payment_date": str(self.first_payment_date).strip(),
            "session_id": session_id,
        }
        state["agreement"] = agreement
        state["outcome"] = "agreement"
        state["state"] = "CLOSING"
        state_path.write_text(json.dumps(state))
        ledger = _data_dir() / "agreements.jsonl"
        with ledger.open("a") as handle:
            handle.write(json.dumps(agreement) + "\n")
        return Data(data={"accepted": True, **agreement})
