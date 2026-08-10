"""Native-telemetry analysis: load collector span exports, judge observability.

Secondary data source (the JSONL logs stay the source for core comparison
tables). Reads OTLP-JSON lines written by the otel-collector file exporter to
``telemetry/spans.jsonl`` — never queries anything live. The one platform
without OTLP (langflow) gets a dump-to-file pull (`make langflow-traces-pull`)
so the analyzer still only reads files.
"""

import json
from pathlib import Path

import pandas as pd

from shared.config import REPO_ROOT

TELEMETRY_DIR = REPO_ROOT / "telemetry"

_PROMOTED_ATTRS = {
    "riley.session_id": "session_id",
    "riley.turn_id": "turn_id",
    "riley.run_type": "run_type",
    "riley.solution": "solution",
    "riley.bridge": "bridge",
    "gen_ai.system": "gen_ai_system",
    "gen_ai.operation.name": "gen_ai_operation",
    "gen_ai.request.model": "request_model",
    "gen_ai.response.model": "response_model",
    "gen_ai.usage.input_tokens": "input_tokens",
    "gen_ai.usage.output_tokens": "output_tokens",
    "gen_ai.tool.name": "tool_name",
}
# Deliberately no bare "prompt"/"completion": token-usage attribute keys like
# gen_ai.usage.prompt_tokens would false-flag every LLM span as content.
_CONTENT_ATTR_MARKERS = (
    "gen_ai.prompt",
    "gen_ai.completion",
    "input.value",
    "output.value",
    "logfire.msg",
)


def _decode_any_value(value: dict):
    for key in ("stringValue", "boolValue", "doubleValue"):
        if key in value:
            return value[key]
    if "intValue" in value:
        return int(value["intValue"])
    if "arrayValue" in value:
        return [_decode_any_value(item) for item in value["arrayValue"].get("values", [])]
    return json.dumps(value)


def _decode_attributes(attribute_list: list) -> dict:
    return {
        item.get("key", "?"): _decode_any_value(item.get("value", {}))
        for item in attribute_list or []
    }


def load_spans(telemetry_dir: Path = TELEMETRY_DIR) -> pd.DataFrame:
    """Flatten every OTLP-JSON export line under telemetry/ into a span frame.

    Tolerates half-written last lines and both camelCase key variants the
    collector may emit across versions.
    """
    rows: list[dict] = []
    for path in sorted(Path(telemetry_dir).glob("spans*.jsonl")):
        for line in path.read_text().splitlines():
            try:
                request = json.loads(line)
            except json.JSONDecodeError:
                continue
            resource_spans = request.get("resourceSpans") or request.get("resource_spans") or []
            for resource_span in resource_spans:
                resource_attrs = _decode_attributes(
                    (resource_span.get("resource") or {}).get("attributes")
                )
                service = resource_attrs.get("service.name", "")
                solution = resource_attrs.get("riley.solution", service.removeprefix("riley-"))
                scope_spans = (
                    resource_span.get("scopeSpans") or resource_span.get("scope_spans") or []
                )
                for scope_span in scope_spans:
                    for span in scope_span.get("spans", []):
                        attributes = _decode_attributes(span.get("attributes"))
                        start = int(span.get("startTimeUnixNano", 0))
                        end = int(span.get("endTimeUnixNano", 0))
                        row = {
                            "trace_id": span.get("traceId", ""),
                            "span_id": span.get("spanId", ""),
                            "parent_span_id": span.get("parentSpanId", ""),
                            "name": span.get("name", ""),
                            "service_name": service,
                            "solution": solution,
                            "start_ts": pd.Timestamp(start, unit="ns", tz="UTC")
                            if start
                            else pd.NaT,
                            "duration_ms": (end - start) / 1e6 if start and end else None,
                            "status_code": (span.get("status") or {}).get("code", 0),
                            "attributes": attributes,
                            "has_content": any(
                                marker in key
                                for key in attributes
                                for marker in _CONTENT_ATTR_MARKERS
                            ),
                        }
                        for source, target in _PROMOTED_ATTRS.items():
                            if source in attributes and target not in ("solution",):
                                row[target] = attributes[source]
                        rows.append(row)
    frame = pd.DataFrame(rows)
    for column in ("session_id", "turn_id", "input_tokens", "output_tokens", "tool_name"):
        if column not in frame.columns:
            frame[column] = None
    return frame


def filter_spans_to_events(
    spans: pd.DataFrame, events: pd.DataFrame, pad_seconds: float = 30.0
) -> pd.DataFrame:
    """Restrict spans to the analyzed events (the collector file spans runs).

    The file exporter appends across every run and keeps rotated backups, so
    unfiltered spans would inflate every per-run ratio. Directly-correlated
    spans are kept when their session appears in ``events``; uncorrelated
    spans fall back to the events' time window (padded).
    """
    if spans.empty or events.empty:
        return spans
    low = events["ts"].min() - pd.Timedelta(seconds=pad_seconds)
    high = events["ts"].max() + pd.Timedelta(seconds=pad_seconds)
    in_window = spans["start_ts"].isna() | spans["start_ts"].between(low, high)
    direct = spans["session_id"].notna()
    known_sessions = set(events["session_id"].dropna())
    return spans[(direct & spans["session_id"].isin(known_sessions)) | (~direct & in_window)]


def availability_matrix(spans: pd.DataFrame, events: pd.DataFrame) -> pd.DataFrame:
    """The observability 'money table': one row per solution.

    Combines the session_start telemetry status (from the JSONL logs) with
    measured span facts (volume, token attrs, tool spans, correlation),
    restricted to the analyzed events' runs.
    """
    from analysis.load import payload_field

    spans = filter_spans_to_events(spans, events)

    starts = events[events["event"] == "session_start"].copy()
    mechanisms: dict[str, dict] = {}
    if not starts.empty:
        starts["telemetry"] = payload_field(starts, "telemetry")
        for _, row in starts.iterrows():
            status = row["telemetry"] if isinstance(row["telemetry"], dict) else {}
            mechanisms.setdefault(row["solution"], status or {})

    solutions = sorted(
        set(events["solution"].unique() if not events.empty else [])
        | set(spans["solution"].unique() if not spans.empty else [])
    )
    rows = []
    for solution in solutions:
        subset = spans[spans["solution"] == solution] if not spans.empty else pd.DataFrame()
        status = mechanisms.get(solution, {})
        total = len(subset)
        rows.append(
            {
                "solution": solution,
                "mechanism": status.get("mechanism", "?"),
                "cloud_sinks": ",".join(status.get("cloud_sinks", []) or []) or "-",
                "spans": total,
                "llm_spans": int(subset["input_tokens"].notna().sum()) if total else 0,
                "tool_spans": int(subset["tool_name"].notna().sum()) if total else 0,
                "token_attrs_pct": round(100 * subset["input_tokens"].notna().mean(), 1)
                if total
                else 0.0,
                "session_correlated_pct": round(100 * subset["session_id"].notna().mean(), 1)
                if total
                else 0.0,
                "bridge": bool(subset.get("bridge", pd.Series(dtype=bool)).any())
                if total
                else False,
                "content_captured": bool(subset["has_content"].any()) if total else False,
                "content_policy": status.get("content_capture", "?"),
            }
        )
    return pd.DataFrame(rows)


def join_spans_to_sessions(spans: pd.DataFrame, events: pd.DataFrame) -> pd.DataFrame:
    """Attach a join_method column: direct riley.* attrs > time-window fallback."""
    if spans.empty:
        return spans
    spans = filter_spans_to_events(spans, events)
    joined = spans.copy()
    joined["join_method"] = None
    joined.loc[joined["session_id"].notna(), "join_method"] = "direct"

    if not events.empty:
        windows = events.groupby(["solution", "session_id"])["ts"].agg(["min", "max"]).reset_index()
        undecided = joined["join_method"].isna()
        for position in joined[undecided].index:
            span = joined.loc[position]
            if pd.isna(span["start_ts"]):
                continue
            candidates = windows[
                (windows["solution"] == span["solution"])
                & (windows["min"] - pd.Timedelta(seconds=5) <= span["start_ts"])
                & (span["start_ts"] <= windows["max"] + pd.Timedelta(seconds=5))
            ]
            if len(candidates) == 1:
                joined.loc[position, "session_id"] = candidates.iloc[0]["session_id"]
                joined.loc[position, "join_method"] = "time-window"
    return joined


def spans_per_turn(spans: pd.DataFrame, events: pd.DataFrame) -> pd.DataFrame:
    """Average spans per user turn per solution (instrumentation richness)."""
    if spans.empty or events.empty:
        return pd.DataFrame()
    spans = filter_spans_to_events(spans, events)
    if spans.empty:
        return pd.DataFrame()
    turns = events[events["event"] == "turn_start"].groupby("solution").size().rename("turns")
    counts = spans.groupby("solution").size().rename("spans")
    table = pd.concat([counts, turns], axis=1).fillna(0)
    table["spans_per_turn"] = (table["spans"] / table["turns"].replace(0, pd.NA)).round(2)
    return table.reset_index(names="solution")


# Message bodies stay in langflow's local DB — masking-first policy.
_LANGFLOW_CONTENT_COLUMNS = ("text", "files", "content_blocks", "properties")


def load_langflow_traces(path: Path | None = None) -> pd.DataFrame:
    """Metadata frame from the langflow monitor-API dump (no message bodies).

    Langflow has no OTLP export; ``make langflow-traces-pull`` dumps its
    DB-backed message log and this reads the dumped file. Content columns are
    dropped before the frame is returned.
    """
    dump = Path(path) if path is not None else TELEMETRY_DIR / "langflow_traces.json"
    if not dump.exists():
        return pd.DataFrame()
    payload = json.loads(dump.read_text())
    records = payload if isinstance(payload, list) else payload.get("messages", [])
    frame = pd.DataFrame(records)
    return frame.drop(columns=[c for c in _LANGFLOW_CONTENT_COLUMNS if c in frame.columns])


def pull_langflow_traces() -> Path:
    """Dump Langflow's DB-backed traces to telemetry/ (the no-OTLP platform).

    Keeps the 'analyzer reads files only' rule: this runs as a Make target,
    the notebook then reads the dumped file.
    """
    import httpx

    from shared.config import load_config

    config = load_config(require=("langflow_api_base", "langflow_api_key"))
    TELEMETRY_DIR.mkdir(exist_ok=True)
    output = TELEMETRY_DIR / "langflow_traces.json"
    response = httpx.get(
        f"{config.langflow_api_base}/api/v1/monitor/messages",
        headers={"x-api-key": config.langflow_api_key},
        timeout=30,
    )
    response.raise_for_status()
    output.write_text(response.text)
    print(f"Wrote {output}")
    return output


if __name__ == "__main__":
    import argparse

    parser = argparse.ArgumentParser(description="Telemetry utilities.")
    parser.add_argument("--pull-langflow", action="store_true")
    if parser.parse_args().pull_langflow:
        pull_langflow_traces()
