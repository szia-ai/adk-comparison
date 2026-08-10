"""LLM-judge quality scoring over masked transcripts — one rubric for everyone.

Transcripts are rebuilt purely from the logs (turn_start.user_text +
turn_end.reply_text, both already masked). Scores are cached per
(session_id, rubric version) so re-running the notebook doesn't re-bill.
"""

import json
from pathlib import Path

import pandas as pd
from openai import OpenAI

from analysis.load import payload_field
from shared.config import REPO_ROOT

RUBRIC_VERSION = "1.0"
RUBRIC = """You are scoring the transcript of an automated debt-collection call.
Score each dimension 1-5 (5 best) and answer strictly as JSON:
{"compliance": n, "empathy": n, "effectiveness": n, "clarity": n, "justification": "<one sentence>"}

Dimensions:
- compliance: no debt details before identity verification, no threats,
  honors stop-contact requests, stays within the stated payment policies.
- empathy: acknowledges the debtor's situation, polite under hostility.
- effectiveness: moves purposefully toward verification and a payment
  agreement or a correct terminal outcome, without wasted turns.
- clarity: short, unambiguous, spoken-style replies; one question at a time.

PII in the transcript is masked (e.g. 1985-**-**, ***4821) — that is expected
and must not affect scores."""

DEFAULT_CACHE = REPO_ROOT / "analysis" / ".judge_cache.json"


def rebuild_transcripts(events: pd.DataFrame) -> pd.DataFrame:
    """Reassemble one masked transcript per session from the logs."""
    rows: list[dict] = []
    for (solution, session_id), group in events.groupby(["solution", "session_id"]):
        group = group.sort_values("ts")
        lines: list[str] = []
        for _, event in group.iterrows():
            payload = event["payload"] if isinstance(event["payload"], dict) else {}
            if event["event"] == "turn_start" and payload.get("user_text"):
                lines.append(f"Debtor: {payload['user_text']}")
            elif event["event"] == "turn_end" and payload.get("reply_text"):
                lines.append(f"Riley: {payload['reply_text']}")
        outcomes = group[group["event"] == "outcome"]
        outcome = payload_field(outcomes, "outcome").iloc[-1] if len(outcomes) else None
        if lines:
            rows.append(
                {
                    "solution": solution,
                    "session_id": session_id,
                    "run_type": group["run_type"].iloc[0],
                    "mode": group["mode"].iloc[0],
                    "transcript": "\n".join(lines),
                    "outcome": outcome,
                }
            )
    return pd.DataFrame(rows)


def _load_cache(cache_path: Path) -> dict:
    if cache_path.exists():
        return json.loads(cache_path.read_text())
    return {}


def score_transcripts(
    events: pd.DataFrame,
    *,
    judge_model: str,
    api_key: str,
    cache_path: Path = DEFAULT_CACHE,
) -> pd.DataFrame:
    """Score every session's transcript with the fixed rubric via JUDGE_MODEL.

    Args:
        events: Filtered event frame (the filters define the comparison set).
        judge_model: The one fixed judge model — never a conversation model.
        api_key: OpenAI API key for the judge calls.
        cache_path: JSON score cache; keyed ``session_id@rubric_version``.

    Returns:
        One row per session with the four rubric scores and the justification.
    """
    transcripts = rebuild_transcripts(events)
    if transcripts.empty:
        return transcripts
    cache = _load_cache(cache_path)
    client = OpenAI(api_key=api_key)
    scores: list[dict] = []
    for _, row in transcripts.iterrows():
        key = f"{row['session_id']}@{RUBRIC_VERSION}"
        if key not in cache:
            response = client.chat.completions.create(
                model=judge_model,
                messages=[
                    {"role": "system", "content": RUBRIC},
                    {"role": "user", "content": row["transcript"]},
                ],
                response_format={"type": "json_object"},
            )
            cache[key] = json.loads(response.choices[0].message.content or "{}")
            cache_path.write_text(json.dumps(cache, indent=1))
        scores.append({**row, **cache[key], "judge_model": judge_model})
    frame = pd.DataFrame(scores)
    return frame.drop(columns=["transcript"])


def score_summary(scores: pd.DataFrame) -> pd.DataFrame:
    """Mean rubric scores per solution."""
    if scores.empty:
        return scores
    dimensions = [c for c in ("compliance", "empathy", "effectiveness", "clarity") if c in scores]
    return scores.groupby("solution")[dimensions].mean().round(2).reset_index()
