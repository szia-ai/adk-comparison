"""verify_identity tool component — deterministic check against debtors.json.

Returns only masked values; increments the attempt counter; 3 failures route
the call to CLOSING with a human-followup flag.
"""

import json
import os
from pathlib import Path

from langflow.custom import Component
from langflow.io import MessageTextInput, Output
from langflow.schema.data import Data

MAX_VERIFY_ATTEMPTS = 3

_DEFAULT_STATE = {
    "state": "GREETING",
    "verified": False,
    "attempts": 0,
    "negotiation_turns": 0,
    "flags": [],
    "agreement": None,
    "outcome": None,
}


def _data_dir() -> Path:
    return Path(os.environ.get("RILEY_DATA_DIR", "/app/riley_data"))


def _state_path(session_id: str) -> Path:
    (_data_dir() / "state").mkdir(parents=True, exist_ok=True)
    return _data_dir() / "state" / f"{session_id}.json"


def _load_state(session_id: str) -> dict:
    path = _state_path(session_id)
    if path.exists():
        return {**_DEFAULT_STATE, **json.loads(path.read_text())}
    return dict(_DEFAULT_STATE)


def _save_state(session_id: str, state: dict) -> None:
    _state_path(session_id).write_text(json.dumps(state))


def _load_debtor(debtor_id: str = "D-001") -> dict:
    debtors = json.loads((_data_dir() / "debtors.json").read_text())
    for debtor in debtors:
        if debtor["id"] == debtor_id:
            return debtor
    raise ValueError(f"unknown debtor {debtor_id}")


class VerifyIdentityTool(Component):
    display_name = "Verify Identity"
    description = (
        "Check the caller's full name, date of birth (YYYY-MM-DD) and account "
        "last-4 against the records. Max 3 attempts."
    )
    name = "VerifyIdentityTool"

    inputs = [
        MessageTextInput(name="full_name", display_name="Full name", tool_mode=True),
        MessageTextInput(name="dob", display_name="Date of birth", tool_mode=True),
        MessageTextInput(name="account_last4", display_name="Account last 4", tool_mode=True),
    ]
    outputs = [Output(name="result", display_name="Result", method="run_check")]

    def run_check(self) -> Data:
        session_id = self.graph.session_id
        state = _load_state(session_id)
        debtor = _load_debtor()
        ok = (
            " ".join(str(self.full_name).split()).lower() == debtor["name"].lower()
            and str(self.dob).strip() == debtor["dob"]
            and str(self.account_last4).strip() == debtor["account_last4"]
        )
        if ok:
            state["verified"] = True
            state["state"] = "NEGOTIATION"
        else:
            state["attempts"] = int(state.get("attempts", 0)) + 1
            if state["attempts"] >= MAX_VERIFY_ATTEMPTS:
                state["state"] = "CLOSING"
                state["outcome"] = "verification_failed"
                state["flags"] = list({*state.get("flags", []), "human_followup"})
        _save_state(session_id, state)
        return Data(
            data={
                "verified": ok,
                "attempts_left": max(0, MAX_VERIFY_ATTEMPTS - int(state.get("attempts", 0))),
                "note": "never reveal which field mismatched",
                "debtor": debtor["name"] if ok else None,
                "account": f"***{debtor['account_last4']}" if ok else None,
            }
        )
