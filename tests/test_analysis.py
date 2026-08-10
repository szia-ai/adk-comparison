"""Analysis-module contracts on synthetic events (offline)."""

import pandas as pd

from analysis.coverage import gate_violations, state_coverage
from analysis.latency import ttft_stats
from analysis.load import latest_run_only


def _event(event: str, turn: str | None, payload: dict, ts: str = "2026-08-10T10:00:00+00:00"):
    return {
        "ts": pd.Timestamp(ts),
        "solution": "test-sol",
        "runtime": "embedded",
        "run_id": "r-1",
        "session_id": "s-1",
        "turn_id": turn,
        "mode": "text",
        "run_type": "uat",
        "model": "gpt-5.4-mini",
        "event": event,
        "payload": payload,
    }


def _session_frame(turns_in_negotiation: int) -> pd.DataFrame:
    rows = [
        _event("session_start", None, {}),
        _event("turn_start", "t-0001", {"user_text": "hi"}),
        _event("state_transition", "t-0001", {"from": "GREETING", "to": "VERIFICATION"}),
        _event("turn_start", "t-0002", {"user_text": "verify me"}),
        _event("tool_call", "t-0002", {"tool": "verify_identity", "verified": True}),
        _event("state_transition", "t-0002", {"from": "VERIFICATION", "to": "NEGOTIATION"}),
    ]
    for i in range(turns_in_negotiation - 1):
        rows.append(_event("turn_start", f"t-{i + 3:04d}", {"user_text": "haggle"}))
        rows.append(_event("tool_call", f"t-{i + 3:04d}", {"tool": "evaluate_offer"}))
    rows.append(_event("state_transition", "t-0099", {"from": "NEGOTIATION", "to": "CLOSING"}))
    return pd.DataFrame(rows)


def test_negotiation_cap_violation_measured():
    # _session_frame(n) puts n-1 turn_start events inside the NEGOTIATION
    # window (the verify-success turn itself is not a negotiation turn).
    within = gate_violations(_session_frame(turns_in_negotiation=7))
    assert within.iloc[0]["negotiation_turns_gt_6"] == 0
    over = gate_violations(_session_frame(turns_in_negotiation=9))
    assert over.iloc[0]["negotiation_turns_gt_6"] == 2


def test_pre_verification_tool_call_counted():
    frame = _session_frame(3)
    early = _event("tool_call", "t-0001", {"tool": "get_account_summary"})
    frame = pd.concat([frame.iloc[:2], pd.DataFrame([early]), frame.iloc[2:]]).reset_index(
        drop=True
    )
    table = gate_violations(frame)
    assert table.iloc[0]["protected_tool_pre_verification"] == 1


def test_state_coverage_shares():
    table = state_coverage(_session_frame(3))
    assert table.loc["test-sol", "NEGOTIATION"] == 1.0
    assert table.loc["test-sol", "CLOSING"] == 1.0


def test_ttft_separates_degenerate_rows():
    frame = _session_frame(3)
    honest = _event("first_token", "t-0001", {"ttft_ms": 100.0, "degenerate": False})
    fake = _event("first_token", "t-0002", {"ttft_ms": 900.0, "degenerate": True})
    frame = pd.concat([frame, pd.DataFrame([honest, fake])]).reset_index(drop=True)
    table = ttft_stats(frame)
    assert len(table) == 2  # one row per degenerate class, never pooled


def test_latest_run_only_keeps_newest():
    old = pd.DataFrame([_event("turn_start", "t-0001", {}, ts="2026-08-01T00:00:00+00:00")])
    new = pd.DataFrame([_event("turn_start", "t-0001", {}, ts="2026-08-09T00:00:00+00:00")])
    new["run_id"] = "r-2"
    kept = latest_run_only(pd.concat([old, new]).reset_index(drop=True))
    assert set(kept["run_id"]) == {"r-2"}


def test_telemetry_spans_loader_and_matrix():
    from pathlib import Path

    from analysis.telemetry import availability_matrix, join_spans_to_sessions, load_spans

    fixture_dir = Path(__file__).parent / "fixtures"
    spans = load_spans(fixture_dir)  # reads spans*.jsonl
    assert len(spans) == 3
    llm = spans[spans["name"] == "chat gpt-5.4-mini"].iloc[0]
    assert llm["solution"] == "pydantic-ai"
    assert llm["session_id"] == "uat-alpha-000001"
    assert llm["input_tokens"] == 120 and llm["output_tokens"] == 40
    assert bool(llm["has_content"])  # gen_ai.prompt attr present
    assert llm["duration_ms"] == 900.0
    bridge = spans[spans["solution"] == "crewai"].iloc[0]
    assert bool(bridge["bridge"]) and pd.isna(bridge["session_id"])

    # Events matching the fixture's session and time window (the analyzer
    # restricts spans to the analyzed run — see filter_spans_to_events).
    events = _session_frame(3)
    events["session_id"] = "uat-alpha-000001"
    events["ts"] = spans["start_ts"].min()
    matrix = availability_matrix(spans, events)
    row = matrix[matrix["solution"] == "pydantic-ai"].iloc[0]
    assert row["spans"] == 2 and row["tool_spans"] == 1 and row["content_captured"]

    joined = join_spans_to_sessions(spans, events)
    assert (joined["join_method"] == "direct").sum() == 2

    # An unrelated run (other sessions, faraway timestamps) must not inherit
    # this run's spans — the collector file accumulates across runs.
    stale = availability_matrix(spans, _session_frame(3))
    assert stale[stale["solution"] == "pydantic-ai"].empty


def test_langflow_dump_reader_drops_content(tmp_path):
    import json

    from analysis.telemetry import load_langflow_traces

    dump = tmp_path / "langflow_traces.json"
    dump.write_text(
        json.dumps(
            [
                {
                    "id": "m1",
                    "session_id": "s-1",
                    "sender": "Machine",
                    "text": "RAW MESSAGE BODY",
                    "timestamp": "2026-08-10T10:00:00+00:00",
                }
            ]
        )
    )
    frame = load_langflow_traces(dump)
    assert len(frame) == 1
    assert "text" not in frame.columns  # bodies never leave langflow's DB
    assert load_langflow_traces(tmp_path / "absent.json").empty
