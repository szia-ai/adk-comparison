"""Load the common JSONL logs into DataFrames with the standard filters.

The analyzer reads logs only — it never runs solutions. Readers tolerate
missing fields (the log schema evolves additively).
"""

import json
from datetime import datetime
from pathlib import Path

import pandas as pd

REQUIRED_COLUMNS = [
    "ts",
    "solution",
    "runtime",
    "run_id",
    "session_id",
    "turn_id",
    "mode",
    "run_type",
    "model",
    "event",
    "payload",
]


def load_events(
    log_dir: Path,
    *,
    solutions: list[str] | None = None,
    mode: str | None = None,
    run_type: str | None = None,
    model: str | None = None,
    since: datetime | None = None,
    until: datetime | None = None,
) -> pd.DataFrame:
    """Load every JSONL event under ``log_dir`` and apply the standard filters.

    Args:
        log_dir: Root log directory (``logs/``), one subfolder per solution.
        solutions: Keep only these solution slugs.
        mode: ``"text"`` or ``"voice"``.
        run_type: ``"manual"`` or ``"uat"``.
        model: Exact configured-model filter (the per-line ``model`` field).
        since: Keep events at/after this timestamp (timezone-aware).
        until: Keep events before this timestamp.

    Returns:
        One row per event; ``payload`` stays a dict column. Empty DataFrame
        (with the schema columns) when nothing matches.
    """
    rows: list[dict] = []
    for path in sorted(Path(log_dir).glob("*/*.jsonl")):
        for line in path.read_text().splitlines():
            try:
                rows.append(json.loads(line))
            except json.JSONDecodeError:
                continue  # half-written last line of a live run
    frame = pd.DataFrame(rows)
    for column in REQUIRED_COLUMNS:
        if column not in frame.columns:
            frame[column] = None
    if frame.empty:
        return frame
    frame["ts"] = pd.to_datetime(frame["ts"], format="ISO8601", utc=True)

    if solutions is not None:
        frame = frame[frame["solution"].isin(solutions)]
    if mode is not None:
        frame = frame[frame["mode"] == mode]
    if run_type is not None:
        frame = frame[frame["run_type"] == run_type]
    if model is not None:
        frame = frame[frame["model"] == model]
    if since is not None:
        frame = frame[frame["ts"] >= pd.Timestamp(since)]
    if until is not None:
        frame = frame[frame["ts"] < pd.Timestamp(until)]
    return frame.reset_index(drop=True)


def latest_run_only(events: pd.DataFrame) -> pd.DataFrame:
    """Keep only each solution's most recent run_id (by first event time)."""
    if events.empty:
        return events
    starts = events.groupby(["solution", "run_id"])["ts"].min().reset_index()
    latest = starts.sort_values("ts").groupby("solution")["run_id"].last()
    keep = set(zip(latest.index, latest.values, strict=True))
    mask = [
        (sol, run) in keep for sol, run in zip(events["solution"], events["run_id"], strict=True)
    ]
    return events[mask].reset_index(drop=True)


def payload_field(events: pd.DataFrame, field: str) -> pd.Series:
    """Extract one payload key as a column (NaN where absent)."""
    return events["payload"].map(lambda p: p.get(field) if isinstance(p, dict) else None)
