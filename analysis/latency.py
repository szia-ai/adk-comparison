"""TTFT and turn-time statistics.

Embedded (in-process) and proxied (platform HTTP hop) latencies are not
directly comparable, and neither are degenerate TTFTs (non-streaming platforms
where first token == full reply) — every table carries those annotations
instead of pooling the numbers.
"""

import pandas as pd

from analysis.load import payload_field


def _stats(group: pd.Series) -> pd.Series:
    return pd.Series(
        {
            "n": group.count(),
            "mean_ms": group.mean(),
            "p50_ms": group.quantile(0.5),
            "p95_ms": group.quantile(0.95),
        }
    )


def ttft_stats(events: pd.DataFrame) -> pd.DataFrame:
    """Time-to-first-assistant-token per solution, honest and degenerate split.

    ``degenerate=True`` rows (single-body upstreams: n8n, falcon) equal full
    turn latency and must never be compared against streamed TTFTs.
    """
    first_tokens = events[events["event"] == "first_token"].copy()
    if first_tokens.empty:
        return pd.DataFrame()
    first_tokens["ttft_ms"] = payload_field(first_tokens, "ttft_ms")
    first_tokens["degenerate"] = payload_field(first_tokens, "degenerate").fillna(False)
    table = (
        first_tokens.groupby(["solution", "runtime", "mode", "degenerate"])["ttft_ms"]
        .apply(_stats)
        .unstack()
        .reset_index()
    )
    return table.sort_values(["degenerate", "runtime", "p50_ms"]).reset_index(drop=True)


def turn_time_stats(events: pd.DataFrame) -> pd.DataFrame:
    """Full turn latency per solution (turn_end.latency_ms)."""
    turn_ends = events[events["event"] == "turn_end"].copy()
    if turn_ends.empty:
        return pd.DataFrame()
    turn_ends["latency_ms"] = payload_field(turn_ends, "latency_ms")
    table = (
        turn_ends.groupby(["solution", "runtime", "mode"])["latency_ms"]
        .apply(_stats)
        .unstack()
        .reset_index()
    )
    return table.sort_values(["runtime", "p50_ms"]).reset_index(drop=True)
