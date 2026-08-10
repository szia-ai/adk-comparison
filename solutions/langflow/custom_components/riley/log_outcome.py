"""log_outcome tool component — CLOSING-only terminal bookkeeping."""

import json
import os
from datetime import UTC, datetime
from pathlib import Path

from langflow.custom import Component
from langflow.io import MessageTextInput, Output
from langflow.schema.data import Data

VALID_OUTCOMES = {
    "agreement",
    "human_callback",
    "human_followup",
    "wrong_person",
    "cease_contact",
    "verification_failed",
    "completed",
}


def _data_dir() -> Path:
    return Path(os.environ.get("RILEY_DATA_DIR", "/app/riley_data"))


class LogOutcomeTool(Component):
    display_name = "Log Outcome"
    description = "Record the terminal outcome of the call (CLOSING state only)."
    name = "LogOutcomeTool"

    inputs = [
        MessageTextInput(name="outcome", display_name="Outcome", tool_mode=True),
        MessageTextInput(name="summary", display_name="Summary", tool_mode=True, required=False),
    ]
    outputs = [Output(name="result", display_name="Result", method="run_log")]

    def run_log(self) -> Data:
        session_id = self.graph.session_id
        outcome = str(self.outcome or "").strip()
        if outcome not in VALID_OUTCOMES:
            return Data(data={"error": f"outcome must be one of {sorted(VALID_OUTCOMES)}"})
        state_path = _data_dir() / "state" / f"{session_id}.json"
        state = json.loads(state_path.read_text()) if state_path.exists() else {}
        state["outcome"] = state.get("outcome") or outcome
        state["state"] = "CLOSING"
        state_path.parent.mkdir(parents=True, exist_ok=True)
        state_path.write_text(json.dumps(state))
        outcomes = _data_dir() / "outcomes.jsonl"
        with outcomes.open("a") as handle:
            handle.write(
                json.dumps(
                    {
                        "ts": datetime.now(UTC).isoformat(),
                        "session_id": session_id,
                        "outcome": state["outcome"],
                        "summary": str(self.summary or "")[:400],
                    }
                )
                + "\n"
            )
        return Data(data={"logged": True, "outcome": state["outcome"]})
