# Riley on the OpenAI Agents SDK — build notes (practice)

## Files

```
solutions/openai_agents/
  context.py       CallContext (typed flags/counters)
  tools.py         7 store-backed @function_tool tools
  agents_build.py  4 Agents, gated handoffs, deterministic input guardrail
  hooks.py         RunHooks → model_call JSONL events
  handler.py       turn driver: prechecks, streaming, fallback rerun, backstops
  app.py           port 8104
tests/test_openai_agents_solution.py   offline tests (SDK run faked)
```

## How it fits together

A turn flows: shared adapter (`shared/adapter.py`, mounted by `app.py` on
port 8104) → `OpenAIAgentsHandler` (`handler.py`) → `Runner.run_streamed`
on the **current state's agent**, one of four `Agent`s from
`agents_build.py`; movement between states happens only via gated handoffs
inside the run. Agents call the `@function_tool`s in `tools.py` (shared
store queries, `CallContext` mutations); streamed text passes the uniform
disclosure/threat scan (the `shared.guards.StreamGuard` logic, inlined in
`_run_streamed` so a violated run can keep draining) before going out as
SSE. Everything is logged twice: JSONL events from the adapter, hooks,
tools, and handoff callbacks — plus SDK traces to the OpenAI dashboard,
mirrored to local OTel by `telemetry.py`'s bridge.

```mermaid
sequenceDiagram
    participant U as Client
    participant A as shared adapter
    participant H as handler.py
    participant R as Runner.run_streamed
    participant T as tools / FileSearch
    U->>A: POST /v1/chat/completions
    A->>H: handle_turn(TurnRequest) [turn_start]
    Note over H: prechecks — cease-contact regex, negotiation turn cap
    H->>R: agents[NEGOTIATION], context=CallContext, session=SQLiteSession, RunConfig(group_id=session_id)
    R->>T: evaluate_offer(...) or FileSearch [tool_call + retrieval label]
    T-->>R: verdict string, CallContext mutated
    opt model requests the closing handoff
        R->>R: on_handoff [state_transition]
    end
    R-->>H: raw_response text deltas → mid-stream guard [model_call via hooks]
    H-->>A: guarded deltas [first_token → ttft_ms]
    A-->>U: SSE chunks, then [outcome, turn_end]
```

Brackets mark shared-JSONL events; `session_start` fires once, before a
session's first `turn_start`.

Lifecycle:

- **Session start** — `build_agents(config)` runs once in `handler.start()`
  (all sessions share the four agents); per new `session_id`,
  `_ensure_session` adds a `CallContext` + `SQLiteSession` to an LRU
  registry, and the adapter emits `session_start` with a settings snapshot.
- **Per turn** — `entry.agent_key` *is* the current state: the run starts
  from that agent (input guardrails run only on a run's first agent, so the
  regex `injection_guard` screens every turn; its tripwire yields a
  scripted refusal). Run items feed the logs — `hooks.py` logs `model_call`
  per LLM round trip, tools log `tool_call`, `on_handoff` logs
  `state_transition` — and `result.last_agent` becomes the next turn's
  starting state.
- **Terminal** — outcomes land on `CallContext.outcome`, set by tools
  (`record_agreement`, `log_cease_contact`, `request_human_followup`) or
  handler backstops; any non-`None` outcome forces `agent_key="CLOSING"`,
  yields `TurnDone`, and ends with a scripted goodbye from
  `shared/guards.py`; later requests get a fixed "call has ended" line.
- **Where state lives** — business flags/counters only in the in-process
  `CallContext` registry (hence one worker); history only in
  `solutions/openai_agents/sessions.sqlite`. A restart keeps transcripts
  but resets flags.

## Versions & API notes

- `openai-agents==0.19.4` (with `[voice,realtime]` extras for phase 4).
- `SQLiteSession` lives in `agents.memory` (not the package root).
- `handoff(..., is_enabled=...)` accepts `(ctx, agent) -> bool` — exactly as
  the design doc promised; `on_handoff` gets only the context wrapper.
- `ModelSettings(reasoning=Reasoning(effort="low"), max_tokens=...)`;
  temperature added only when configured.
- The design's `@tool` from `agents.decorators` doesn't exist in 0.19.4 —
  `@function_tool` is the working decorator.

## Settings

Model `DEFAULT_MODEL`, fallback rerun on `ModelBehaviorError`/
`MaxTurnsExceeded` with `RunConfig(model=FALLBACK_MODEL)` and a
`fallback=True` model_call log. `max_turns=8` per SDK run. PROMPT_VERSION 1.0
via `build_system_prompt(state)` + `RECOMMENDED_PROMPT_PREFIX`.

## Runbook

```bash
make openai-agents-backend        # port 8104
make uat SOLUTION=openai-agents
```

`solutions/openai_agents/sessions.sqlite` holds SDK conversation history
(gitignored); delete it for a fully clean slate.

## Observability

- **JSONL**: `session_start` now snapshots telemetry status + `kb_retrieval`;
  `objection_kb_search` tool_call events carry the retrieval label — the
  shared engine reports its mode from `tools.py`, and hosted FileSearchTool
  calls (RILEY_VS_ID + vector mode) are logged as `retrieval:
  hosted-file-search` from streamed `file_search_call` run items in
  `handler.py`. No `telemetry_link` event here: the dashboard join key is
  the session id itself (`RunConfig.group_id`).
- **Native**: SDK trace processors. The default processor keeps exporting to
  the OpenAI Traces dashboard; `app.py:_init_telemetry()` additionally
  registers `OtelBridgeProcessor` (`telemetry.py`) via `add_trace_processor`,
  mirroring SDK spans onto OTel labeled `riley.bridge=true` — an
  approximation, not native OTLP. Init runs under `telemetry.guarded_init`,
  fail-silent: a missing collector never affects a run.
- **Watch a run locally**: `make otel-up` before `make openai-agents-backend`;
  spans land in `telemetry/spans.jsonl`. `COMPOSE_PROFILES=debug make otel-up`
  also starts Jaeger at http://localhost:16686 — pick the
  `riley-openai-agents` service (point `OTEL_EXPORTER_OTLP_ENDPOINT` at `http://localhost:4319`, Jaeger's
  ingest, only if eyeballing live).
- **Flagship dashboard**: no extra key — it rides `OPENAI_API_KEY`. Open
  platform.openai.com → Dashboard → Traces; traces group by our session ids
  via `RunConfig(group_id=session_id)`.
- **PII**: SDK traces and the dashboard may carry raw content — local /
  synthetic sessions only; the masked JSONL is the only publishable artifact.

Quantitative comparison lives in the notebook's "Native observability"
section; qualitative in `docs/monitoring.md`.

## Gotchas

1. **Input guardrails only run on the first agent of a run** — that's *why*
   the handler starts each turn from the current state's agent rather than
   letting one root agent re-route every turn.
2. **Fallback rerun vs session memory**: a failed run may already have
   appended items to `SQLiteSession`; the handler counts items before the run
   and `pop_item()`s back on failure, otherwise the retry duplicates history.
3. **Negotiation turn counting lives in the handler**, not in
   `evaluate_offer` (the design counted there — turns without an offer check
   would have been free).
4. **The lockout backstop is required in practice**: a small model sometimes
   answers "that didn't match" for the third time without calling the closing
   handoff. Deterministic postcheck closes the call regardless.
5. `result.last_agent` maps back to a state key by identity/name — keep agent
   names unique.

## Reusing this stack for another app

Build order for a new app on openai-agents (crib the named Riley file at
each step):

1. **Context dataclass** (`context.py`) — every flag/counter your gates
   will read; no SDK imports. It, not the model, is the source of truth.
2. **One `Agent` per phase** (`agents_build.py::build_agents`) —
   instructions = `RECOMMENDED_PROMPT_PREFIX` + your prompt builder; map
   shared model settings once (`build_model_settings`).
3. **Tools** (`tools.py`) — async `@function_tool`s taking
   `RunContextWrapper[YourContext]`; mutate `ctx.context`, wrap sync I/O in
   `asyncio.to_thread`, return strings that *instruct* the model
   ("VERIFIED — hand off …"). Schemas come from signatures + docstrings.
4. **Handoffs as your transition table** (`agents_build.py`) — one
   `handoff(target, is_enabled=<context predicate>, on_handoff=<hook>)` per
   legal edge; `is_enabled` hides illegal moves from the model entirely,
   `on_handoff` (`_transition_to`) logs and mutates state.
5. **Session memory** (`handler.py::_ensure_session`) —
   `SQLiteSession(session_id, db_path=...)` replays history for you; it
   does not persist your context object — decide where that lives.
6. **Streaming loop** (`handler.py::_run_streamed`) — `Runner.run_streamed`
   then iterate `stream_events()`: forward only `ResponseTextDeltaEvent`
   deltas, watch `run_item_stream_event` for hosted-tool activity, map
   `result.last_agent` back to your state key.
7. **Guardrails** (`agents_build.py::injection_guard` + the guard block in
   `_run_streamed`) — `@input_guardrail` fires on the run's *first* agent
   only (so start from the current agent, not a router); catch
   `InputGuardrailTripwireTriggered` where you call the Runner.
8. **Traces** (`app.py::_init_telemetry`, `telemetry.py`) — set
   `RunConfig(workflow_name=..., group_id=<session id>)`; the default
   processor is the OpenAI dashboard, a `TracingProcessor` subclass
   bridges the same spans anywhere else.

What transfers as-is:

- `shared/` adapter + logging + guards — transport, JSONL + masking, the
  `StreamGuard`/scripted-lines machinery (only the regex and goodbye
  constants are domain-specific).
- `OtelBridgeProcessor` (`telemetry.py`) — nothing Riley-specific; register
  via `add_trace_processor` and any Agents SDK app gets OTLP.
- The `group_id` trick — dashboard traces join your own logs by session id,
  no extra `telemetry_link` event needed.
- The KB pattern (`agents_build.py::_kb_tool` +
  `tools.py::objection_kb_search`) — one config switch between hosted
  `FileSearchTool` and a local function tool, instructions patch included.

What to swap: the agent set and handoff topology (your states and edges),
the tool bodies (your backend), the context fields (your flags and
counters), and the prompt files under `prompts/`.

**Fit.** Best when the app is conversation-shaped with a handful of phases:
`is_enabled` gates made each transition two lines, `SQLiteSession` erased
history bookkeeping, and tracing + retrieval were zero-setup (the dashboard
rides `OPENAI_API_KEY`; hosted `FileSearchTool` slotted in for the local KB
tool). It costs you a driver: with no state machine, `handler.py`
re-derives the current state and backstops transitions the model forgets —
the lockout backstop fired in practice (gotcha 4). And the closed default
exporter meant writing the OTel bridge (`riley.bridge=true`) to get OTLP at
all. For deterministic pipelines rather than delegation between
conversational specialists, a graph framework will fight you less.
