"""get_account_summary tool component — refuses until the session is verified."""

import json
import os
from pathlib import Path

from langflow.custom import Component
from langflow.io import Output
from langflow.schema.data import Data


def _data_dir() -> Path:
    return Path(os.environ.get("RILEY_DATA_DIR", "/app/riley_data"))


def _load_state(session_id: str) -> dict:
    path = _data_dir() / "state" / f"{session_id}.json"
    if path.exists():
        return json.loads(path.read_text())
    return {}


class AccountSummaryTool(Component):
    display_name = "Get Account Summary"
    description = "Balance, days overdue and creditor — only after verification."
    name = "AccountSummaryTool"

    inputs: list = []
    outputs = [Output(name="summary", display_name="Summary", method="run_summary")]

    def run_summary(self) -> Data:
        state = _load_state(self.graph.session_id)
        if not state.get("verified"):
            raise ValueError("verification_required: do not discuss any debt details")
        debtors = json.loads((_data_dir() / "debtors.json").read_text())
        debtor = debtors[0]
        return Data(
            data={
                "account": f"***{debtor['account_last4']}",
                "creditor": debtor["creditor"],
                "balance_usd": debtor["balance"],
                "days_overdue": debtor["days_overdue"],
            }
        )
