# Riley on CrewAI — build notes (practice)

## Files

```
solutions/crewai/
  state.py        CallState (pydantic) + CURRENT tool context
  tools.py        6 crewai @tool functions (module-context bound)
  agents_build.py LLM helpers: classify/extract/negotiate + escalation
  flow.py         RileyFlow: @start ingest → @router dispatch → @listen phases
  handler.py      fresh Flow per turn, handler-held state dumps
  app.py          port 8106 (telemetry env pinned BEFORE crewai imports)
tests/test_crewai_solution.py  offline (helpers faked, real Flow machinery)
```

## How it fits together

Outermost in: the shared adapter (`shared/adapter.py`, mounted by `app.py` on
port 8106) owns transport, session identity, and the transport-level JSONL
events; `CrewAIHandler.handle_turn` (`handler.py`) looks up the session's held
state dump; every turn builds a **fresh `RileyFlow`** (`flow.py`) and runs
`kickoff_async(inputs=dump+user_message)` — `@start` ingests the turn, the
`@router` picks the phase in plain Python, and the matching `@listen` method
does the work through `agents_build.py` LLM helpers and the `tools.py` `@tool`
functions, all hitting the shared store; the negotiation reply passes
whole-reply `guard_reply` (the other phases speak scripted/templated lines)
before landing in `state.last_reply`. Every layer writes the shared JSONL via
`log_event`, and crewai's event bus is mirrored into local OTel spans by
`solutions/crewai/telemetry.py` — the two tracks of the dual-track contract.

One NEGOTIATION turn:

```mermaid
sequenceDiagram
  participant U as Client
  participant A as Adapter (shared/adapter.py)
  participant H as CrewAIHandler (handler.py)
  participant F as RileyFlow (flow.py, fresh)
  participant W as Agent.kickoff + @tool → data/store
  U->>A: POST /v1/chat/completions (user text)
  Note over A: JSONL turn_start (+ session_start on turn 1)
  A->>H: handle_turn(TurnRequest)
  H->>F: kickoff_async(inputs = held state dump + user_message)
  F->>F: @start ingest_turn → @router dispatch ⇒ "negotiation"
  F->>W: run_negotiation_agent(last 16 transcript lines)
  Note over W: JSONL model_call + tool_call · event bus → bridge OTel spans
  W-->>F: raw reply
  F->>F: guard_reply(verified) → state.last_reply (JSONL guardrail if replaced)
  F-->>H: kickoff returns → handler stores state.model_dump()
  H-->>A: whole reply (+ TurnDone when phase hit DONE)
  A-->>U: one SSE content chunk · JSONL first_token (degenerate ttft), turn_end/outcome
```

Lifecycle:

- **Session start** — nothing to boot: the first request makes the handler
  create a `_SessionEntry` whose dump holds just `session_id`, `debtor_id`,
  `debtor_name` (store lookup via `asyncio.to_thread`); every other field
  takes its `CallState` default on the first kickoff. The adapter emits
  `session_start` with the settings snapshot; sessions are LRU-bounded
  (`MAX_LIVE_SESSIONS = 512`).
- **Per turn** — Flow instances are one-shot: fresh `RileyFlow()` per turn,
  rehydrated through `kickoff_async(inputs=...)`, dumped back with
  `state.model_dump()` after — the handler-held dict of dumps replaces
  crewai's `@persist()` (theory.md "Sessions" has the why). Inside the turn
  `agents_build._run` absorbs the `Agent.kickoff` quirk (it may return a
  result *or* a coroutine — the helper awaits either) and runs the
  default→fallback escalation; negotiation tool side-effects travel through
  `ToolCallContext` (`bind_call`/`require_call`, `state.py`), not the flow.
- **Terminal** — a closing phase sets `phase="DONE"` plus an outcome; the
  handler yields `TurnDone(outcome)` and flips `entry.terminal`, so later
  turns short-circuit to `CALL_ENDED_LINE` without touching a Flow.
- **Where state lives** — entirely in the handler's in-process
  `OrderedDict[str, _SessionEntry]` of `CallState` dumps; the Flow itself
  keeps nothing between turns.

## Versions & API notes

- `crewai==1.15.14` (plain, no `[tools]` extra — our tools are hand-rolled
  from core `crewai.tools`). Python `<3.14` — this pin decides the repo's
  Python version.
- `Flow.kickoff_async(inputs=...)` merges inputs into the structured state;
  `@router(method)` returns a route label matched by `@listen("label")`.
- `Agent.kickoff(messages)` (LiteAgent path) returns an output whose `.raw`
  is the text; may return a coroutine — the helper awaits either.
- `LLM(model="openai/gpt-5.4-mini", max_tokens=...)`; temperature only when
  configured.
- Env killswitches, set before any crewai import (in `app.py`):
  `CREWAI_DISABLE_TELEMETRY=true`, `CREWAI_TRACING_ENABLED=false`,
  `CREWAI_STORAGE_DIR=solutions/crewai/.crewai`.

## Runbook

```bash
make crewai-backend           # port 8106
make uat SOLUTION=crewai
```

## Observability

- **JSONL (comparison source):** `session_start` now snapshots telemetry
  status + `kb_retrieval`; `objection_kb_search` `tool_call` payloads carry
  `retrieval` (`native-vector` — crewai Knowledge/Chroma, one
  `StringKnowledgeSource` per entry, `score_threshold=0.0` to disable
  crewai's 0.6 default cutoff for parity — degrading to `shared-vector`/
  `keyword` via the shared engine).
  No `telemetry_link` events: there is no cloud trace to link to.
- **Native track:** none exportable — crewai's flagship tracing sits behind
  an app.crewai.com login and stays OFF (`CREWAI_DISABLE_TELEMETRY=true`,
  `CREWAI_TRACING_ENABLED=false` in `app.py`, pinned before imports). Local
  spans come from our event-bus bridge (`solutions/crewai/telemetry.py`,
  registered by `_init_telemetry()` in `app.py` under
  `telemetry.guarded_init` — fail-silent, bounded timeouts). LLM spans pair
  by event `call_id` (crewai dispatches handlers on a thread pool); tool
  spans are built retroactively from `ToolUsageFinishedEvent` timestamps.
  All carry `riley.bridge=true` and NO message bodies.
- **Watching a run:** `make otel-up` before `make crewai-backend`; spans
  land in `telemetry/spans.jsonl`. `COMPOSE_PROFILES=debug make otel-up`
  also starts Jaeger at http://localhost:16686 — pick the `riley-crewai`
  service (point `OTEL_EXPORTER_OTLP_ENDPOINT` at `http://localhost:4319` (Jaeger) only if
  eyeballing live).
- **Flagship dashboard:** none here — the AMP dashboard requires a crewai
  account; we don't activate it, so there is no `.env` key for it.
- **PII:** native spans/dashboards may carry raw content in general —
  local/synthetic sessions only; the masked JSONL is the sole publishable
  artifact (this bridge additionally omits bodies by design).
- Quantitative comparison: notebook's "Native observability" section;
  qualitative: `docs/monitoring.md`.

## Gotchas

1. **Import-time env flags matter** — crewai reads telemetry settings at
   import; setting them after is too late.
2. Flow instances are one-shot here: fresh `RileyFlow()` per turn, state
   carried as a dict by the handler. Re-kicking a used instance is undefined
   territory.
3. `verbose=True` on agents prints unmasked content to stdout — keep it off.
4. No `knowledge_sources` on agents: keeps ChromaDB/embeddings entirely out
   of the runtime path (the KB is the shared store tool).
5. Flow kickoff has real overhead (~1s in tests even with fake LLMs) — worth
   remembering when reading latency stats.

## Reusing this stack for another app

Build order for a new app on crewai Flows, with the Riley file to crib:

1. **State model first** — pydantic, every field the router needs to
   dispatch, plus `user_message` in / `last_reply` out (`state.py::CallState`).
2. **Flow class as the state machine** — `@start` ingest, one `@router`
   returning route labels from plain Python, one `@listen("label")` per phase;
   transitions stay in logged plain code (`flow.py::RileyFlow`, `_transition`).
3. **LLM helpers per phase** — role/goal/backstory from your prompt files, a
   `_run`-style wrapper that awaits `Agent.kickoff`'s maybe-coroutine, logs
   `model_call`, and escalates default→fallback (`agents_build.py`).
4. **Tools** — `crewai.tools.@tool` functions are context-blind, so crib the
   `ToolCallContext` + `bind_call`/`require_call` side-channel from
   `state.py`; have tools return instruction-shaped strings (`DENIED:`,
   `ACCEPTED:`) and log one `tool_call` each (`tools.py`).
5. **Knowledge** — for crewai-native retrieval crib `_get_knowledge`
   (`tools.py`): one `StringKnowledgeSource` **per entry** (a single-file
   source collapses into one chunk) and `score_threshold=0.0` — crewai's 0.6
   default cutoff silently drops hits; keep a non-vector fallback path.
6. **Session strategy** — fresh Flow per turn plus a handler-held dict of
   `model_dump()`s with a terminal flag, not `@persist()` (`handler.py`).
7. **Entrypoint** — pin `CREWAI_DISABLE_TELEMETRY`, `CREWAI_TRACING_ENABLED`,
   `CREWAI_STORAGE_DIR` **before the first crewai import**, then mount the
   adapter (`app.py`).
8. **Observability** — register an event-bus bridge for OTel spans
   (`telemetry.py`): LLM spans pair by event `call_id`, tool spans are built
   retroactively from finish-event timestamps (handlers run on a thread pool).
9. **Tests** — fake the module-level LLM helpers, keep the real Flow
   machinery (`tests/test_crewai_solution.py`).

**What transfers as-is:** everything in `shared/` (adapter + session
registry, JSONL logging with masking, `guard_reply`, guarded telemetry init),
the event-bus bridge (only the imported event classes are crewai-specific),
and the KB degrade chain (native-vector → shared-vector → keyword) in
`objection_kb_search`.

**What to swap:** the router's label map and phase methods, the agents'
role/goal/backstory and which phases get an LLM at all, the `@tool` set and
the `ToolCallContext` fields they need, and the prompt files under
`prompts/`.

**Fit:** the decorator FSM over typed pydantic state is the best part —
dispatch stays readable Python and the LLM runs only where a phase asks for
it, which is exactly what a hard-gated app wants. The costs all showed up
here: `kickoff` returns whole replies (no token streaming, so TTFT is
degenerate by construction), tools can't see call context without a
module-level holder, and the flagship observability sits behind an
app.crewai.com login — getting spans meant hand-rolling the event-bus
bridge. Budget for the dependency tail too: crewai's `<3.14` pin decides the
whole repo's Python version.
