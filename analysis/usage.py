"""Token, cost, tool-call, and error statistics from the common logs."""

import pandas as pd

from analysis.load import payload_field
from analysis.pricing import price_for


def token_cost_stats(events: pd.DataFrame) -> pd.DataFrame:
    """Tokens and estimated cost per solution from model_call events.

    model_call payload convention: ``{"model": ..., "input_tokens": n,
    "output_tokens": n, "latency_ms": ..., "fallback": bool}``. Solutions that
    cannot expose token counts (some proxied platforms) appear with NaN.
    """
    calls = events[events["event"] == "model_call"].copy()
    if calls.empty:
        return pd.DataFrame()
    calls["call_model"] = payload_field(calls, "model").fillna(calls["model"])
    calls["input_tokens"] = pd.to_numeric(payload_field(calls, "input_tokens"), errors="coerce")
    calls["output_tokens"] = pd.to_numeric(payload_field(calls, "output_tokens"), errors="coerce")
    calls["fallback"] = payload_field(calls, "fallback").fillna(False)

    def _cost(row) -> float:
        price = price_for(row["call_model"])
        if price.input_per_mtok is None or price.output_per_mtok is None:
            return float("nan")
        return (
            row["input_tokens"] / 1e6 * price.input_per_mtok
            + row["output_tokens"] / 1e6 * price.output_per_mtok
        )

    calls["cost_usd"] = calls.apply(_cost, axis=1)
    return (
        calls.groupby(["solution", "runtime", "call_model"])
        .agg(
            calls=("event", "count"),
            fallback_calls=("fallback", "sum"),
            input_tokens=("input_tokens", "sum"),
            output_tokens=("output_tokens", "sum"),
            cost_usd=("cost_usd", "sum"),
        )
        .reset_index()
    )


def tool_call_stats(events: pd.DataFrame) -> pd.DataFrame:
    """Tool-call counts per solution and tool name."""
    calls = events[events["event"] == "tool_call"].copy()
    if calls.empty:
        return pd.DataFrame()
    calls["tool"] = payload_field(calls, "tool").fillna("<unnamed>")
    return (
        calls.groupby(["solution", "tool"])
        .size()
        .rename("calls")
        .reset_index()
        .pivot(index="solution", columns="tool", values="calls")
        .fillna(0)
        .astype(int)
    )


def kb_retrieval_stats(events: pd.DataFrame) -> pd.DataFrame:
    """KB retrieval mechanism per solution (native/shared/hosted/keyword).

    Reads the additive ``retrieval`` field on objection_kb_search tool_calls;
    older logs without it count as ``keyword``.
    """
    calls = events[events["event"] == "tool_call"].copy()
    if calls.empty:
        return pd.DataFrame()
    calls["tool"] = payload_field(calls, "tool")
    calls = calls[calls["tool"] == "objection_kb_search"]
    if calls.empty:
        return pd.DataFrame()
    calls["retrieval"] = payload_field(calls, "retrieval").fillna("keyword")
    return (
        calls.groupby(["solution", "retrieval"])
        .size()
        .rename("calls")
        .reset_index()
        .pivot(index="solution", columns="retrieval", values="calls")
        .fillna(0)
        .astype(int)
    )


def error_stats(events: pd.DataFrame) -> pd.DataFrame:
    """Error events per solution and error type."""
    errors = events[events["event"] == "error"].copy()
    if errors.empty:
        return pd.DataFrame()
    errors["type"] = payload_field(errors, "type").fillna("<unknown>")
    return errors.groupby(["solution", "type"]).size().rename("count").reset_index()
