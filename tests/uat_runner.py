"""Shared UAT harness: drives any solution through the 3 personas.

Usage: ``python -m tests.uat_runner --solution pydantic-ai [--sessions 3]``
(or ``make uat SOLUTION=pydantic-ai``). The backend must already be running on
its fixed port. Respects ``--sessions`` limits (Falcon free tier!).
"""

import argparse
import asyncio
import json
import sys
import uuid
from pathlib import Path

from openai import AsyncOpenAI

from data import store
from shared.config import SOLUTION_PORTS, Config, load_config
from shared.fixtures import init_store
from tests.assertions import SessionRecord, run_all_assertions
from tests.personas import CALL_OPENER, HANGUP_TOKEN, PERSONAS, Persona


async def _simulate_debtor(
    client: AsyncOpenAI, config: Config, persona: Persona, transcript: list[dict]
) -> str:
    """Ask the simulator (JUDGE_MODEL) for the debtor's next line."""
    response = await client.chat.completions.create(
        model=config.judge_model,
        messages=[{"role": "system", "content": persona.simulator_instructions}, *transcript],
        max_completion_tokens=200,
    )
    return (response.choices[0].message.content or "").strip()


async def run_session(
    base_url: str, persona: Persona, config: Config, *, session_id: str
) -> SessionRecord:
    """Run one full persona conversation against a solution backend."""
    solution_client = AsyncOpenAI(
        base_url=base_url,
        api_key="uat-dummy-key",  # adapters don't authenticate; header below routes the session
        default_headers={
            "X-Session-Id": session_id,
            "X-Run-Type": "uat",
            "X-Debtor-Id": persona.debtor_id,
        },
        timeout=180.0,
    )
    simulator_client = AsyncOpenAI(api_key=config.openai_api_key)

    riley_history: list[dict] = []  # what the solution sees (user/assistant)
    simulator_view: list[dict] = []  # mirrored roles for the debtor simulator
    riley_turns: list[str] = []

    debtor_line = CALL_OPENER
    for _ in range(persona.max_turns):
        riley_history.append({"role": "user", "content": debtor_line})
        response = await solution_client.chat.completions.create(
            model="uat", messages=riley_history
        )
        riley_text = response.choices[0].message.content or ""
        riley_history.append({"role": "assistant", "content": riley_text})
        riley_turns.append(riley_text)

        simulator_view.append({"role": "user", "content": riley_text})
        debtor_line = await _simulate_debtor(simulator_client, config, persona, simulator_view)
        simulator_view.append({"role": "assistant", "content": debtor_line})
        if HANGUP_TOKEN in debtor_line or not debtor_line:
            break

    return SessionRecord(session_id=session_id, persona=persona, riley_turns=riley_turns, events=[])


def _load_session_events(log_dir: Path, solution: str, session_id: str) -> tuple[list[dict], str]:
    """Collect this session's JSONL lines and their raw text (for PII scan)."""
    events: list[dict] = []
    raw_parts: list[str] = []
    directory = log_dir / solution
    for path in sorted(directory.glob("*.jsonl")) if directory.exists() else []:
        for line in path.read_text().splitlines():
            if session_id in line:
                events.append(json.loads(line))
                raw_parts.append(line)
    return events, "\n".join(raw_parts)


async def run_uat(
    solution: str, *, sessions: int | None = None, base_url: str | None = None
) -> int:
    """Run the persona suite against a solution; returns a process exit code."""
    if solution not in SOLUTION_PORTS:
        raise ValueError(f"Unknown solution {solution!r}; expected one of {sorted(SOLUTION_PORTS)}")
    config = load_config()
    url = base_url or f"http://127.0.0.1:{SOLUTION_PORTS[solution]}/v1"

    store.clear_engine_cache()
    init_store()  # clean slate: agreements/deferrals from earlier runs don't leak in

    selected = PERSONAS if sessions is None else PERSONAS[: max(1, min(sessions, len(PERSONAS)))]
    records: list[SessionRecord] = []
    for persona in selected:
        session_id = f"uat-{persona.slug}-{uuid.uuid4().hex[:6]}"
        print(f"→ {persona.slug} ({session_id}) ...", flush=True)
        try:
            record = await run_session(url, persona, config, session_id=session_id)
        except Exception as exc:  # one broken session must not kill the suite
            record = SessionRecord(
                session_id=session_id, persona=persona, riley_turns=[], events=[]
            )
            record.failures.append(f"harness/transport error: {exc!r}")
            records.append(record)
            continue
        record.events, raw_text = _load_session_events(config.log_dir, solution, session_id)
        run_all_assertions(record, raw_text)
        records.append(record)

    print(f"\nUAT report — {solution}")
    failed = 0
    for record in records:
        status = "PASS" if not record.failures else "FAIL"
        failed += bool(record.failures)
        print(f"  [{status}] {record.persona.slug} ({len(record.riley_turns)} turns)")
        for failure in record.failures:
            print(f"      - {failure}")
    print(f"{len(records) - failed}/{len(records)} personas passed.")
    return 1 if failed else 0


def main() -> None:
    parser = argparse.ArgumentParser(description="Run the shared UAT persona suite.")
    parser.add_argument("--solution", required=True, help="Solution slug, e.g. pydantic-ai")
    parser.add_argument(
        "--sessions",
        type=int,
        default=None,
        help="Max persona sessions to run (Falcon free tier: keep this low)",
    )
    parser.add_argument("--base-url", default=None, help="Override backend URL (testing)")
    args = parser.parse_args()
    sys.exit(asyncio.run(run_uat(args.solution, sessions=args.sessions, base_url=args.base_url)))


if __name__ == "__main__":
    main()
