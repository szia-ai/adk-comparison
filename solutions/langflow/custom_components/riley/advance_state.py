"""advance_state tool component — GREETING-only legal transitions."""

import json
import os
from pathlib import Path

from langflow.custom import Component
from langflow.io import BoolInput, Output
from langflow.schema.data import Data

LEGAL = {"GREETING": {"VERIFICATION", "CLOSING"}}


def _state_path(session_id: str) -> Path:
    root = Path(os.environ.get("RILEY_DATA_DIR", "/app/riley_data"))
    (root / "state").mkdir(parents=True, exist_ok=True)
    return root / "state" / f"{session_id}.json"


class AdvanceStateTool(Component):
    display_name = "Confirm Right Party"
    description = (
        "Record whether the answerer is the account holder; advances GREETING "
        "to VERIFICATION (confirmed) or CLOSING (wrong person)."
    )
    name = "AdvanceStateTool"

    inputs = [BoolInput(name="confirmed", display_name="Confirmed", tool_mode=True)]
    outputs = [Output(name="result", display_name="Result", method="run_advance")]

    def run_advance(self) -> Data:
        session_id = self.graph.session_id
        path = _state_path(session_id)
        state = json.loads(path.read_text()) if path.exists() else {"state": "GREETING"}
        if state.get("state") != "GREETING":
            return Data(data={"error": "only legal from GREETING"})
        if self.confirmed:
            state["state"] = "VERIFICATION"
            result = {"status": "confirmed", "next": "verify identity"}
        else:
            state["state"] = "CLOSING"
            state["outcome"] = "wrong_person"
            state.setdefault("flags", []).append("wrong_person")
            result = {"status": "wrong_party", "next": "polite goodbye, zero details"}
        path.write_text(json.dumps(state))
        return Data(data=result)
