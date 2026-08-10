# Riley on Pydantic AI — build notes (practice)

## Files

```
solutions/pydantic_ai/
  state.py    CallState (counters/flags), TurnChannel (inbox/outbox queues), CallDeps
  guards.py   cease-contact regex precheck + disclosure/threat output guard
  tools.py    5 store-backed tools; ModelRetry on rule-violating agreements
  agents.py   4 Agents (typed outputs), FallbackModel, shared model settings
  graph.py    4 BaseNodes + GraphBuilder wiring; scripted goodbyes; transitions
  hooks.py    agent registry + model_call logging (tokens, served model, fallback flag)
  handler.py  TurnHandler: session registry, graph task lifecycle, channel protocol
  app.py      create_adapter_app(PydanticAiHandler(config), config)  → port 8101
tests/test_pydantic_ai_solution.py   offline tests (scripted agents, no API key)
```

## How it fits together

Every turn walks the same chain, each link owning one job: `shared/adapter.py`
(`create_adapter_app`) does transport — endpoint, session identity, SSE, and
the transport-side JSONL events; `handler.py` does session lifecycle — an LRU
registry of live calls and one long-lived asyncio task per session running the
whole pydantic-graph, bridged only by the `TurnChannel` queue pair from
`state.py`; `graph.py` nodes own control flow and run one per-state `Agent`
(`agents.py`) per turn via `hooks.py::run_state_agent` (per-agent history,
`model_call` event); tools (`tools.py`) fetch every business fact from the
shared SQLite store (`data/store.py`) inside `asyncio.to_thread`;
deterministic guards (`shared/guards.py`, re-exported by local `guards.py`)
run in node code around each model call; and everything logs twice — masked
JSONL via `shared/logging.py::log_event`, native Logfire spans via `app.py`.

```mermaid
sequenceDiagram
    participant C as Client
    participant A as adapter (shared/adapter.py)
    participant H as PydanticAiHandler
    participant G as graph task (Negotiation node)
    participant M as Agent via hooks.py
    participant S as data/store.py
    C->>A: POST /v1/chat/completions
    A->>H: handle_turn(TurnRequest)  [JSONL: turn_start]
    H->>G: inbox.put(user_text), parked receive_user() wakes
    G->>M: run_state_agent("negotiation")
    M->>S: evaluate_offer tool, store call in to_thread
    S-->>M: policy decision  [JSONL: tool_call]
    M-->>G: typed NegotiationReply  [JSONL: model_call]
    G->>G: guard_reply(say)  [JSONL: guardrail on hit]
    G->>H: channel.say(), exactly once, re-park on inbox
    H-->>A: whole reply as one delta  [JSONL: first_token, degenerate]
    A-->>C: SSE chunks + [DONE]  [JSONL: turn_end]
```

Lifecycle:

- **Session start** (first turn of an unseen id): the adapter resolves the id
  (`X-Session-Id` header → body `session_id` → message-prefix hash), emits
  `session_start`; the handler builds `CallState`/`CallDeps`/`TurnChannel` and
  spawns `graph.run(...)` as one task, parked in `Greeting` on `receive_user()`.
- **Each turn**: under the per-session lock, user text goes into the inbox;
  the handler awaits exactly one `Say` (150 s timeout). The parked node
  wakes: cease-contact regex on raw input → one `run_state_agent` call →
  `guard_reply` on the typed `.say` → one `channel.say()`. The whole reply
  is one delta (`first_token` stamped degenerate), streamed out as SSE.
- **Between turns**: all state is process memory (`CallState`, histories,
  the parked coroutine) — hence `--workers 1`, LRU eviction at 256 sessions.
- **Terminal**: the ending node pushes `Say` + `Final(outcome)` back-to-back;
  the handler yields `TurnDone`, later turns get `CALL_ENDED_LINE`; a crash
  becomes an apology + `Final("human_followup")` + an adapter `error` event.
- **PII masking**: at the JSONL boundary only (`shared/logging.py`, every
  payload, unconditionally); SSE output and Logfire spans stay raw, local-only.

## Versions & API drift encountered

- `pydantic-ai==2.27.0`, `pydantic-graph==2.27.0` (design doc assumed 2.20).
- **GraphBuilder wiring changed vs. v1 tutorials**: register `BaseNode`
  classes with `builder.add(builder.node(NodeClass), ...)`, declare the entry
  with `builder.add(builder.edge_from(builder.start_node).to(Greeting))`, and
  start the run with `graph.run(state=…, deps=…, inputs=Greeting())` — the
  start node is passed as `inputs`, not positionally.
- `pydantic-ai-harness` (InputGuard/OutputGuard from the design) **does not
  exist**; `Agent(capabilities=…)` exists but ships no ready guard classes.
  Replaced with the deterministic `guards.py` layer.
- Reasoning effort rides `model_settings={"extra_body": {"reasoning":
  {"effort": "low"}}}` on the default `openai:` (Responses API) route.

## Settings

- Model: `DEFAULT_MODEL` (gpt-5.4-mini) with `FALLBACK_MODEL` via
  `FallbackModel` — the served model is logged per call, so escalations are
  visible in `model_call.fallback`.
- `PROMPT_VERSION 1.0`; system prompts composed by `build_system_prompt(state)`
  — base + guardrails + one playbook per agent.
- Temperature: not sent (empty `DEFAULT_TEMPERATURE`), logged as such in
  `session_start`.

## Runbook

```bash
make pydantic-ai-backend                 # port 8101
curl -s localhost:8101/health
make uat SOLUTION=pydantic-ai            # needs OPENAI_API_KEY in .env
make frontend-chat                       # Open WebUI → pick "riley-pydantic-ai"
```

Offline: `pytest tests/test_pydantic_ai_solution.py` runs the whole graph with
scripted agent outputs — no key, no network.

## Sample JSONL (one verified turn)

```json
{"event":"turn_start","payload":{"user_text":"Alex Johnson, 1985-**-**, ***4821"}}
{"event":"tool_call","payload":{"tool":"verify_identity","verified":true,"mismatched_fields":[],"attempts_left":3}}
{"event":"model_call","payload":{"model":"gpt-5.4-mini","agent":"verification","latency_ms":812.4,"input_tokens":903,"output_tokens":41,"fallback":false}}
{"event":"state_transition","payload":{"from":"VERIFICATION","to":"NEGOTIATION","reason":"verified"}}
{"event":"first_token","payload":{"ttft_ms":1094.0,"degenerate":true}}
{"event":"turn_end","payload":{"latency_ms":1101.2,"reply_text":"Thank you, you're verified. ...","interrupted":false}}
```

## Observability

- **JSONL track**: `session_start` now snapshots telemetry status +
  `kb_retrieval`; `tool_call` for `objection_kb_search` carries the retrieval
  label (`native-vector` via pydantic-ai `Embedder` in `tools.py
  _native_kb_search`, degrading to `shared-vector`/`keyword`); no
  `telemetry_link` events — correlation rides span attributes instead.
- **Native mechanism**: Logfire SDK. `app.py _init_telemetry()` calls
  `logfire.configure(send_to_logfire="if-token-present",
  additional_span_processors=[telemetry.otlp_span_processor(config),
  telemetry.RileyContextSpanProcessor()])` + `logfire.instrument_pydantic_ai()`,
  wrapped in `telemetry.guarded_init` — fail-silent, bounded export timeouts,
  a missing collector never affects a run.
- **Watching a run locally**: `make otel-up` *before* `make
  pydantic-ai-backend`; spans land in `telemetry/spans.jsonl`.
  `COMPOSE_PROFILES=debug make otel-up` also starts Jaeger at
  <http://localhost:16686> — pick the `riley-pydantic-ai` service. Point
  `OTEL_EXPORTER_OTLP_ENDPOINT` at `http://localhost:4319` (Jaeger) only when
  eyeballing live.
- **Flagship dashboard**: Logfire cloud, activated solely by `LOGFIRE_TOKEN`
  in `.env` (free account at logfire.pydantic.dev; create a project, copy a
  write token). Restart the backend, run a session, open the project's trace
  view — agent runs, model calls, and tool calls appear as nested spans.
  Logfire scrubbing defaults apply to captured content.
- **PII**: native spans/dashboards may carry raw content — local/synthetic
  data only; the masked JSONL is the only publishable artifact.
- Quantitative comparison lives in the notebook's "Native observability"
  section; qualitative in `docs/monitoring.md`.

## Gotchas

1. **One `say()` per turn is a hard protocol invariant.** A node that
   transitions after detecting wrong-person must *not* speak — the Closing
   node owns that turn's goodbye. Two `say()`s for one turn would desync every
   later turn by one reply.
2. **`Say` + `Final` ordering relies on asyncio.Queue.put not yielding** on an
   unbounded queue — both markers are enqueued before the handler wakes. Don't
   add an `await` between them.
3. **Graph-task exceptions are invisible until awaited** — the handler wraps
   `graph.run` and converts crashes into an apology line + `human_followup`
   plus a raised error for the adapter's `error` event. Without this, a crash
   would deadlock the turn on `outbox.get()`.
4. **Counters in tools vs nodes**: `verify_attempts` increments in the tool
   (each failed check = one attempt, even two in one turn); the *cap* check
   lives in the node. Keep both halves in sync with the shared semantics.
5. Sessions are in-process; `--workers 1` is mandatory (the Makefile target
   sets it).

## Reusing this stack for another app

Build order for a new app on this stack (crib the named Riley file per step):

1. Model state as a dataclass (deterministic counters/flags — nothing the LLM
   owns) plus one typed output model per phase with `Literal` decision fields
   — crib `state.py` (`CallState`) and the `*Reply` models in `agents.py`.
2. Build the framework-free core first: rules + a store every tool must query
   — crib `data/rules.py`, `data/store.py`.
3. Write tools as plain async functions over `RunContext[YourDeps]` — store
   call in `asyncio.to_thread`, deterministic state mutation, `tool_call`
   event, `ModelRetry` on violations — crib `tools.py` (`record_agreement`).
4. Declare one `Agent` per phase — canonical instructions, `output_type`,
   tools scoped so only the phase allowed to see sensitive data owns the
   sensitive tool, `FallbackModel` from central config — crib `agents.py`.
5. Encode phases as `BaseNode` dataclasses whose `run()` return annotations
   *are* the legal transition map; caps/routing as `if` statements — crib
   `graph.py` (`build_graph` already encodes the post-drift v2 wiring).
6. Pick the turn transport; request/response HTTP driving a conversation-loop
   graph needs the inversion wholesale — task per session, `TurnChannel`
   queues, one `say()` per turn, `Say`+`Final` — crib `state.py`, `handler.py`.
7. Put deterministic guards between model output and the user: raw-input
   precheck + whole-reply `guard_reply` (or `StreamGuard` when you stream
   prose) — crib `shared/guards.py` and its call sites in `graph.py`.
8. Wrap in the shared adapter, log `model_call` in a hook layer, and write
   offline tests that monkeypatch the agent runner with scripted outputs —
   crib `app.py`, `hooks.py`, `tests/test_pydantic_ai_solution.py`.

What transfers as-is:

- `shared/adapter.py` — implement the `TurnHandler` protocol; endpoint,
  session identity, SSE, and the transport JSONL events come free.
- `shared/logging.py` + `shared/telemetry.py` — contextvar `log_event`,
  unconditional masking, fail-silent OTel init (`app.py::_init_telemetry`).
- The guard shape from `shared/guards.py` — precheck + output scan + logged
  `guardrail` + safe replacement line.
- The KB pattern from `data/kb.py` — committed doc-embedding cache keyed by a
  content fingerprint, live query embedding only, loud keyword degrade;
  `tools.py::_native_kb_search` is its framework-native twin.

What to swap:

- Prompt content — keep `PROMPT_VERSION` and the base/guardrails/playbook mix.
- Tool bodies + store schema — keep the to_thread / log / `ModelRetry` shape.
- `CallState` fields, caps, and the `Literal` decision vocabularies.
- Node return annotations (the legal-move map), outcome set, scripted goodbyes.
- Guard regexes — disclosure/threat patterns are Riley-specific.

Fit: pydantic-graph earns its keep when the phase set and legal transitions
are known upfront and violations must be structurally impossible — typed
returns plus per-phase tool scoping enforce more than any prompt, and the
scripted-agent offline tests fall out nearly free. The costs are the ones
this build hit: `GraphBuilder` wiring drifted from every tutorial (docs lag
source), the promised guard classes don't exist (the regex layer is yours to
write), and there is no pause/resume or realtime-voice primitive — the
`TurnChannel` inversion and the STT→agent→TTS voice path are on you. Without
hard gates — one open-ended tool loop — skip the graph: a bare `Agent` keeps
the typed outputs and tool ergonomics, the parts worth taking everywhere.
