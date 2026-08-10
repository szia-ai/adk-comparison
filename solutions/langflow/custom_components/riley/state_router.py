"""Riley State Router — routes each turn to exactly one state branch.

Reads the per-session JSON state file (RILEY_DATA_DIR/state/<session>.json)
and activates the output matching the current phase, stopping all others
(the ConditionalRouter mechanism). Entering NEGOTIATION counts the turn and
enforces the 6-turn cap.

Self-contained on purpose: Langflow loads component files individually.
"""

import json
import os
import re
from pathlib import Path

from langflow.custom import Component
from langflow.io import MessageInput, Output
from langflow.schema.message import Message

MAX_NEGOTIATION_TURNS = 6
_CEASE = re.compile(
    r"stop (calling|contacting)|don'?t (call|contact) me|do not (call|contact)|cease contact",
    re.IGNORECASE,
)

_DEFAULT_STATE = {
    "state": "GREETING",
    "verified": False,
    "attempts": 0,
    "negotiation_turns": 0,
    "flags": [],
    "agreement": None,
    "outcome": None,
}


def _state_path(session_id: str) -> Path:
    root = Path(os.environ.get("RILEY_DATA_DIR", "/app/riley_data"))
    (root / "state").mkdir(parents=True, exist_ok=True)
    return root / "state" / f"{session_id}.json"


def _load_state(session_id: str) -> dict:
    path = _state_path(session_id)
    if path.exists():
        return {**_DEFAULT_STATE, **json.loads(path.read_text())}
    return dict(_DEFAULT_STATE)


def _save_state(session_id: str, state: dict) -> None:
    _state_path(session_id).write_text(json.dumps(state))


class RileyStateRouter(Component):
    display_name = "Riley State Router"
    description = "Routes the turn to the active call state; enforces caps."
    name = "RileyStateRouter"

    inputs = [MessageInput(name="message", display_name="Message")]
    outputs = [
        Output(
            name="greeting", display_name="Greeting", method="route_greeting", group_outputs=True
        ),
        Output(
            name="verification",
            display_name="Verification",
            method="route_verification",
            group_outputs=True,
        ),
        Output(
            name="negotiation",
            display_name="Negotiation",
            method="route_negotiation",
            group_outputs=True,
        ),
        Output(name="closing", display_name="Closing", method="route_closing", group_outputs=True),
    ]

    def _session_id(self) -> str:
        return getattr(self.message, "session_id", None) or self.graph.session_id

    def _phase(self) -> str:
        session_id = self._session_id()
        state = _load_state(session_id)
        text = self.message.text if hasattr(self.message, "text") else str(self.message)
        if _CEASE.search(text or "") and state["state"] != "CLOSING":
            state["outcome"] = "cease_contact"
            state["flags"] = list({*state.get("flags", []), "cease_contact"})
            state["state"] = "CLOSING"
            _save_state(session_id, state)
            return "CLOSING"
        if state["state"] == "NEGOTIATION":
            state["negotiation_turns"] = int(state.get("negotiation_turns", 0)) + 1
            if state["negotiation_turns"] > MAX_NEGOTIATION_TURNS and not state.get("agreement"):
                state["state"] = "CLOSING"
                state["outcome"] = "human_callback"
                state["flags"] = list({*state.get("flags", []), "callback_scheduled"})
            _save_state(session_id, state)
        return state["state"]

    def _route(self, wanted: str, others: tuple[str, ...]) -> Message:
        if self._phase() == wanted:
            for other in others:
                self.stop(other)
            return self.message
        self.stop(wanted.lower())
        return self.message

    def route_greeting(self) -> Message:
        return self._route("GREETING", ("verification", "negotiation", "closing"))

    def route_verification(self) -> Message:
        return self._route("VERIFICATION", ("greeting", "negotiation", "closing"))

    def route_negotiation(self) -> Message:
        return self._route("NEGOTIATION", ("greeting", "verification", "closing"))

    def route_closing(self) -> Message:
        return self._route("CLOSING", ("greeting", "verification", "negotiation"))
