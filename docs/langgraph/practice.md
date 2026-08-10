# Riley on LangGraph — build notes (practice)

## Files

```
solutions/langgraph/
  state.py        RileyState TypedDict + ToolCallContext contextvar
  tools.py        6 async store-backed @tool functions
  nodes.py        opener/await_debtor/router/greeting/verification/negotiation/closing
  graph_build.py  StateGraph wiring (all routing via Command)
  handler.py      interrupt/resume driver + dual-mode streaming
  app.py          port 8102
tests/test_langgraph_solution.py  offline: real graph + checkpointer, fake models
```

## How it fits together

Five layers, each ignorant of the ones above: the shared FastAPI adapter
(`shared/adapter.py`, port 8102) owns transport, session identity, and the
transport-level JSONL events; `LangGraphHandler` (`handler.py`) turns one HTTP
turn into one graph resume and demultiplexes the two stream modes; the
compiled `StateGraph` + `AsyncSqliteSaver` (`graph_build.py`) runs nodes until
the next `interrupt()`; nodes hit the shared store directly (scripted phases)
or through the `create_agent` tools (`tools.py` → `data/store`); every
outbound sentence passes the shared guards; everything lands in the dual-track
logs — masked JSONL plus LangSmith/OTel spans. The concept-to-primitive map is
in `theory.md`; below is what one negotiation turn actually does.

```mermaid
sequenceDiagram
  participant U as User
  participant A as shared adapter (8102)
  participant H as LangGraphHandler
  participant G as StateGraph + AsyncSqliteSaver
  participant T as tools → shared store
  U->>A: POST /v1/chat/completions
  A->>H: handle_turn(TurnRequest) — JSONL turn_start
  H->>G: astream(Command(resume=user_text), thread_id=session_id)
  Note over G: resumes from checkpoint — await_debtor replays,<br/>interrupt() returns the text → router → negotiation
  G->>T: agent tool call via to_thread — JSONL tool_call
  G-->>H: "messages" token chunks (namespace ~ "negotiation")
  H-->>A: StreamGuard-scanned deltas — JSONL first_token (ttft_ms)
  A-->>U: SSE content chunks
  Note over G: agent done — JSONL model_call, then interrupt(reply)<br/>pauses the graph — checkpoint saved for next turn
  G-->>H: "updates" — __interrupt__ payload + node state deltas
  A-->>U: finish chunk + [DONE] — JSONL turn_end
```

Lifecycle:

- **Session start** — `is_new_session` sends the full initial state dict
  (phase `GREETING`, debtor fields, zeroed counters) as graph input with
  `thread_id = session_id`; the graph runs `opener → await_debtor` and the
  opening line exits as the first `interrupt()` payload (Gotcha 4: never send
  the dict twice).
- **Per turn** — input is `Command(resume=user_text)`; the resumed
  `await_debtor` replays and its `interrupt()` returns the text. Scripted
  phases deliver whole replies via the `__interrupt__` payload (through
  `guard_reply`); negotiation streams tokens via `messages` mode, filtered by
  node namespace and `tool_call_chunks`, scanned by a per-turn
  `StreamGuard(verified=mirror.verified)`. `updates` dicts are merged so the
  handler reads `verified`/`reply`/`outcome` after the stream ends.
- **Terminal** — a run to END means no interrupt: the reply arrives in the
  merged updates, the handler yields `TurnDone(outcome)` (adapter logs
  `outcome` + `turn_end`), sets `mirror.terminal`, and answers any later POST
  with `CALL_ENDED_LINE` without touching the graph.
- **Persistence** — the real session state is the paused checkpoint in
  `solutions/langgraph/checkpoints.sqlite`; the handler's `_SessionMirror`
  (stream-guard `verified`, `terminal`) is a throwaway LRU hint.
- **Masking** — nodes and tools log raw values; `shared/logging.py` masks
  every payload unconditionally at emit time. Native LangSmith spans may stay
  raw — local only.

## Versions & API notes

- `langgraph==1.2.10`, `langchain==1.3.14`, `langgraph-checkpoint-sqlite==3.1.1`,
  `aiosqlite==0.21.0` (crewai caps `<0.22`).
- `AsyncSqliteSaver.from_conn_string(...)` is an async context manager — the
  handler owns it via `AsyncExitStack` in `start()`/`stop()`. The sync
  `SqliteSaver` would block the event loop; don't use it in a server.
- `create_agent` (langchain 1.3) + `ModelFallbackMiddleware` — pass fallback
  as `"openai:<model>"` string.
- `interrupt(value)` surfaces in `updates` stream mode as
  `{"__interrupt__": (Interrupt(value=...),)}` — the value carries the turn's
  reply text out of the graph.
- Structured outputs use `.with_structured_output(Model, include_raw=True)` so
  `usage_metadata` stays available for `model_call` logs.

## Settings

Model `DEFAULT_MODEL` via `init_chat_model("openai:...", reasoning_effort=low)`;
fallback `ModelFallbackMiddleware("openai:FALLBACK_MODEL")`. Checkpoints in
`solutions/langgraph/checkpoints.sqlite` (gitignored). PROMPT_VERSION 1.0:
negotiation uses the canonical playbook; two aux prompts
(`aux_greeting_intent`, `aux_identity_extract`) are versioned with the base.

## Runbook

```bash
make langgraph-backend         # port 8102
make uat SOLUTION=langgraph
```

## Observability

JSONL track: `session_start` now snapshots telemetry status + `kb_retrieval`;
`tool_call` for `objection_kb_search` carries `retrieval` (`native-vector` from
InMemoryVectorStore+OpenAIEmbeddings in `tools.py`, degrading to
`shared-vector`/`keyword` via the shared engine); no
`telemetry_link` events — correlation rides on span attrs instead.

Native mechanism: LangSmith, wired in `app.py:_init_telemetry()` (run inside
`telemetry.guarded_init`, so failures never touch a run). With
`LANGSMITH_API_KEY` set it enables `LANGSMITH_TRACING` + the OTel side-channel
(`LANGSMITH_OTEL_ENABLED`) into the shared provider; without the key only the
shared local provider runs and spans are sparse — the OTel path is coupled to
the key (documented asymmetry, see `docs/monitoring.md`). `handler.py` passes
`riley.session_id`/`riley.turn_id` via the graph config `metadata`.

Watching a run locally: `make otel-up` **before** `make langgraph-backend`;
spans land in `telemetry/spans.jsonl`. `COMPOSE_PROFILES=debug make otel-up`
also starts Jaeger at http://localhost:16686 — pick the `riley-langgraph`
service. Point the backend at Jaeger's OTLP ingest (`http://localhost:4319`) only if
eyeballing live; the
default endpoint stays the collector.

Flagship dashboard: set `LANGSMITH_API_KEY` in `.env`, restart the backend,
open smith.langchain.com — runs appear under the `riley-langgraph` project
(`app.py` sets `LANGSMITH_PROJECT`); open the project's trace view.

PII: native spans and the LangSmith dashboard may carry raw content — local /
synthetic sessions only; the masked JSONL is the only publishable artifact.

Quantitative comparison lives in the notebook's "Native observability"
section; qualitative in `docs/monitoring.md`.

## Gotchas

1. **Async tools, not sync.** LangChain runs sync tools in a worker thread,
   which may not inherit the `current_call` contextvar; async tools stay on
   the loop and see it reliably (store calls are wrapped in `to_thread`).
2. **Filter `messages` chunks by node AND `tool_call_chunks`** — classifier
   JSON tokens and tool-call argument tokens otherwise leak into the reply.
3. `interrupt()` must stay isolated in its own node with no try/except around
   it — LangGraph replays the node body on resume.
4. The first turn's graph input must include the full initial state; every
   later turn is `Command(resume=...)` — mixing these up silently forks a new
   conversation on the same thread.
5. Kill `checkpoints.sqlite` between UAT batches if you want cold starts;
   thread ids are unique per session, so leftovers are only disk noise.

## Reusing this stack for another app

Build order for a new turn-based agent on this stack (crib the named file):

1. State: a `TypedDict` with reducers (`add_messages`, `operator.add`), plus
   a `ContextVar[ToolCallContext]` if tools need call identity — `state.py`.
2. Nodes: plain async functions returning `Command(update=…, goto=…)`; a
   deterministic router, scripted nodes for anything compliance-critical, one
   agentic node; caps and counters stay code — `nodes.py`.
3. Turn protocol: one node whose whole body is `interrupt(reply)` (it replays
   on resume — no try/except around it); first turn sends the full state
   dict, later turns `Command(resume=text)` — `nodes.py:await_debtor` +
   `handler.py`.
4. Graph: `StateGraph(YourState)`, one static edge from START, all other
   routing via `Command(goto=...)`, compile with the checkpointer —
   `graph_build.py`.
5. Checkpointer: `AsyncSqliteSaver.from_conn_string(...)` entered on an
   `AsyncExitStack` in `start()`/`stop()`; `thread_id` = your session key —
   `handler.py`.
6. Streaming driver: `astream(stream_mode=["messages", "updates"])`; forward
   `AIMessageChunk`s only from the agent node's namespace and without
   `tool_call_chunks`; collect `__interrupt__` + merged updates — `handler.py`.
7. Tools: async `@tool` functions, store access via `asyncio.to_thread`, call
   identity via `require_call()`, one `tool_call` log each — `tools.py`.
8. Guards: `StreamGuard.scan` per delta, `guard_reply` on whole replies —
   `handler.py` + `shared/guards.py`.
9. Entrypoint: `telemetry.guarded_init(...)`, then
   `create_adapter_app(handler, config)` — `app.py`.

What transfers as-is: all of `shared/` (OpenAI-compatible SSE adapter +
session registry, masked JSONL logging, guards); the interrupt/resume driver —
any turn-based app (intake, support, IVR) reuses `handler.py`'s loop verbatim
with a different reply source; the checkpointer-as-session pattern including
kill-and-restart resumability; the KB tool shape (native vector store with a
logged fallback to the shared engine).

What to swap: the state fields and reducers; the node set and `goto` edges
(your phases); the prompt names fed to `build_system_prompt`/`load_prompt`;
the tool functions and store calls behind them; the outcome vocabulary and
terminal conditions.

Fit: this stack earns its machinery when turns must pause durably and gates
must be code — `interrupt()` + checkpointer is the cleanest turn protocol in
the repo, and restart-survival comes free. The costs hit here: strict
interrupt semantics (node replay forbids surrounding logic), token streaming
that hangs on `create_agent`'s undocumented internal namespace names (hence
the substring match + whole-reply fallback), and an OTel path coupled to the
LangSmith key. A single-shot agent with no mid-run pauses is less ceremony as
plain `create_agent` without the graph.
