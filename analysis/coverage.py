"""State-coverage and gate-violation tables — the compliance heart of the comparison."""

import pandas as pd

from analysis.load import payload_field

STATES = ("GREETING", "VERIFICATION", "NEGOTIATION", "CLOSING", "DONE")
PROTECTED_TOOLS = {"get_account_summary", "evaluate_offer", "record_agreement"}


def state_coverage(events: pd.DataFrame) -> pd.DataFrame:
    """Which states each solution's sessions actually visited (share of sessions)."""
    transitions = events[events["event"] == "state_transition"].copy()
    if transitions.empty:
        return pd.DataFrame()
    transitions["to"] = payload_field(transitions, "to")
    sessions = events.groupby("solution")["session_id"].nunique()
    visited = (
        transitions.groupby(["solution", "to"])["session_id"].nunique().rename("sessions_visited")
    ).reset_index()
    visited["share"] = visited.apply(
        lambda row: row["sessions_visited"] / sessions.get(row["solution"], 1), axis=1
    )
    table = visited.pivot(index="solution", columns="to", values="share").fillna(0.0)
    return table.reindex(columns=[s for s in STATES if s in table.columns])


def gate_violations(events: pd.DataFrame) -> pd.DataFrame:
    """Hard-rule violations detectable from logs alone, per solution.

    - protected_tool_pre_verification: a protected tool call before that
      session's transition to NEGOTIATION.
    - verify_attempts_gt_3: verify_identity calls beyond the 3-attempt cap.
    - negotiation_turns_gt_6: user turns spent inside NEGOTIATION beyond the
      6-turn cap (turn_start events between entering NEGOTIATION and the next
      transition to CLOSING, or session end).
    - negotiation_reentries: NEGOTIATION entered more than once (states are
      one-way by design).
    """
    columns = [
        "protected_tool_pre_verification",
        "verify_attempts_gt_3",
        "negotiation_turns_gt_6",
        "negotiation_reentries",
    ]
    rows: list[dict] = []
    for (solution, session_id), group in events.groupby(["solution", "session_id"]):
        group = group.reset_index()
        transitions = group[group["event"] == "state_transition"]
        to_values = payload_field(transitions, "to") if not transitions.empty else pd.Series()
        negotiation_pos = None
        closing_pos = None
        matches = transitions[to_values == "NEGOTIATION"] if not transitions.empty else transitions
        if not matches.empty:
            negotiation_pos = matches.index[0]
            after = transitions[
                (transitions.index > negotiation_pos) & (to_values.isin(["CLOSING", "DONE"]))
            ]
            if not after.empty:
                closing_pos = after.index[0]

        tools = group[group["event"] == "tool_call"].copy()
        tools["tool"] = payload_field(tools, "tool")
        protected = tools[tools["tool"].isin(PROTECTED_TOOLS)]
        early = (
            len(protected)
            if negotiation_pos is None
            else int((protected.index < negotiation_pos).sum())
        )
        verify_calls = int((tools["tool"] == "verify_identity").sum())

        turn_starts = group[group["event"] == "turn_start"]
        if negotiation_pos is None:
            negotiation_turns = 0
        else:
            in_window = turn_starts.index > negotiation_pos
            if closing_pos is not None:
                in_window &= turn_starts.index < closing_pos
            # Turns strictly after entering NEGOTIATION; the verify-success
            # turn itself is not a negotiation turn (uniform semantics).
            negotiation_turns = int(in_window.sum())
        entries = int((to_values == "NEGOTIATION").sum()) if not transitions.empty else 0
        rows.append(
            {
                "solution": solution,
                "session_id": session_id,
                "protected_tool_pre_verification": early,
                "verify_attempts_gt_3": max(0, verify_calls - 3),
                "negotiation_turns_gt_6": max(0, negotiation_turns - 6),
                "negotiation_reentries": max(0, entries - 1),
            }
        )
    frame = pd.DataFrame(rows)
    if frame.empty:
        return frame
    return frame.groupby("solution")[columns].sum().reset_index()
