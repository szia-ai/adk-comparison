# Riley on Microsoft Agent Framework — build notes (practice)

## Files

```
solutions/agent_framework/
  domain.py         typed messages (CallInput → ... → CallSummary) + CallState
  tools.py          make_negotiation_tools(state): 6 @tool closures
  agents_build.py   classify/extract/negotiate helpers with fallback + model_call logs
  executors.py      4 Executors (@handler + @response_handler pairs)
  workflow_build.py WorkflowBuilder wiring with conditional edges
  handler.py        request_info ↔ HTTP turn mapping
  app.py            port 8107
tests/test_agent_framework_solution.py  offline (LLM helpers faked, real workflow)
```

## How it fits together

Layers, outermost in: the shared FastAPI adapter (`shared/adapter.py`) owns
HTTP/SSE and the transport JSONL events; `handler.py` maps each HTTP turn onto
the workflow's request_info protocol; the workflow (`workflow_build.py`) is a
`WorkflowBuilder` graph of four per-state `Executor`s holding all
deterministic logic; executors call the LLM helpers in `agents_build.py`
(plain-text classify + JSON-in-prompt extract for greeting/verification, a
tool-carrying `Agent` for negotiation); tools (`tools.py`) are closures over
`CallState` hitting the shared store/KB in `data/`; each negotiation reply
passes through the whole-turn `shared.guards.guard_reply` *inside the
executor*, before it becomes the request_info payload; JSONL events and native
gen_ai spans (wired in `app.py`) are emitted all along. Concept→primitive
mapping: theory.md.

One negotiation turn (bracketed = JSONL events; streaming is turn-level —
`Agent.run` returns finished text, so the reply leaves as one SSE chunk and
`first_token` is flagged `degenerate`):

```mermaid
sequenceDiagram
    participant U as User
    participant A as shared adapter (8107)
    participant H as handler.py
    participant X as NegotiationExecutor
    participant M as Agent (agents_build + tools)
    participant D as data/ store + KB
    U->>A: POST /v1/chat/completions [turn_start]
    A->>H: handle_turn(TurnRequest)
    H->>X: wf.run(responses={pending_id: user_text})
    X->>M: run_negotiation_agent(transcript[-16:], tools)
    M->>D: objection_kb_search(query)
    D-->>M: guidance [tool_call, retrieval label]
    M-->>X: reply.text [model_call, fallback flag]
    X->>X: guard_reply(reply) [guardrail if tripped]
    X-->>H: ctx.request_info(reply) parks workflow
    H-->>A: whole reply via get_request_info_events()
    A-->>U: one SSE delta [first_token/ttft_ms, turn_end]
```

Lifecycle:

- **Session start** — first turn for a `session_id`: `_ensure_session`
  (`handler.py`) builds a fresh `CallState` + workflow per session (LRU cap
  256); `wf.run(CallInput)` fires `GreetingExecutor.on_call`, whose
  request_info payload is the scripted opening — the first user message only
  triggers the call, and turn 1 never touches a model. Adapter logs
  `session_start` (settings + telemetry snapshot).
- **Per turn** — the handler answers the parked request
  (`run(responses={pending_request_id: user_text})`); the owning executor's
  `@response_handler` resumes. Aux LLM calls parse plain text (intent label)
  or a regex-extracted JSON block (identity) — no structured-output API.
  Deterministic gates live in executor code (`MAX_VERIFY_ATTEMPTS`,
  `MAX_NEGOTIATION_TURNS`, unclear/stall caps — each trip logs
  `state_transition` and routes a typed message toward closing) and in the
  handler (cease-contact regex short-circuits before the workflow resumes).
- **Terminal** — every closing route converges on `ClosingExecutor`, which
  `yield_output`s a `CallSummary`; the handler sees `get_outputs()`, yields
  goodbye + `TurnDone(outcome)` (adapter logs `outcome`, `turn_end`) and marks
  the session terminal — later turns get the scripted call-ended line.
- **State** — all of it on the one `CallState` injected into the four
  executors, plus `pending_request_id`/`terminal` in the handler's
  `_SessionEntry`; in-process only (`--workers 1`), checkpointing off (see
  Gotcha 4) — a restart drops parked sessions.

## Versions & API notes

- Packages: `agent-framework-core==1.13.0` + `agent-framework-openai==1.12.0`.
  The `agent-framework` **metapackage is not installable** in this venv — it
  caps `fastapi<0.140` (via ag-ui) and pulls pre-release Azure deps. The two
  subpackages carry everything used here.
- `WorkflowBuilder(start_executor=...)` (constructor kwarg, not
  `set_start_executor` — pre-1.0 blogs are wrong), `add_edge(a, b,
  condition=...)`, `wf.run(msg)` / `wf.run(responses={id: value})`.
- `@response_handler` must be `(self, original_request, response, ctx)` —
  a 3-param version raises at class definition time.
- `ctx.request_info(request_data=..., response_type=str)` returns immediately
  (fire-and-park); without a matching `@response_handler` the framework
  degrades it to an instant `None` and logs a warning — surprising, watch for
  that warning in dev.
- `Agent(client=OpenAIChatClient(model=..., api_key=...), instructions=...,
  tools=[...])`; `response.text` is the reply.

## Settings

Model `DEFAULT_MODEL`; fallback = rerun the whole agent call on
`FALLBACK_MODEL` after any exception (logged `fallback=True`). Turn-level
streaming (`streaming_native=False`). PROMPT_VERSION 1.0 (negotiation playbook
+ the two aux prompts).

## Runbook

```bash
make agent-framework-backend    # port 8107
make uat SOLUTION=agent-framework
```

## Observability

**JSONL track.** `session_start` now snapshots telemetry status +
`kb_retrieval`; `objection_kb_search` tool_call events carry the retrieval
label (`shared-vector`, degrading to keyword on cache/embedding failure). No
`telemetry_link` events here — correlation rides the `riley.*` span attrs
from `attach_context_processor()` instead.

**Native mechanism.** Built-in observability, wired in `app.py`:
`telemetry.pin_env(config, slug="agent-framework")` (pins
`OTEL_SERVICE_NAME=riley-agent-framework` + OTLP endpoint),
`ENABLE_INSTRUMENTATION=true`, then
`agent_framework.observability.configure_otel_providers()`. Spans follow the
gen_ai semconv. `ENABLE_SENSITIVE_DATA` stays **unset** → no
prompt/completion content in spans — the most privacy-conscious default of
the 8 SDKs. Init is fail-silent via `telemetry.guarded_init`; a missing
collector never affects a run.

**Watching a run.** `make otel-up` before `make agent-framework-backend`;
spans land in `telemetry/spans.jsonl`. `COMPOSE_PROFILES=debug make otel-up`
also starts Jaeger at http://localhost:16686 — pick the
`riley-agent-framework` service (point `OTEL_EXPORTER_OTLP_ENDPOINT` at
Jaeger's OTLP ingest, `http://localhost:4319`, only if eyeballing live). DevUI / Azure Monitor exist upstream
but are out of scope here — the Jaeger debug profile is the dashboard.

**PII.** Even with content capture off, native spans/dashboards may carry raw
attributes — local/synthetic sessions only; the masked JSONL is the only
publishable artifact.

Quantitative comparison: notebook's "Native observability" section;
qualitative: `docs/monitoring.md`.

## Gotchas

1. **One request_info per turn is an invariant, not a convention** — a code
   path that requests twice desynchronizes every following turn; a path that
   neither requests nor sends leaves the workflow silently parked.
2. Executor state goes on `self`/`CallState` — locals in `@handler` don't
   survive to the `@response_handler` (separate supersteps).
3. `result.get_outputs()` returns raw yielded values (our `CallSummary`), and
   `get_request_info_events()` returns `WorkflowEvent`s with `.request_id` and
   `.data` — the two "what happened this turn" sources.
4. Checkpointing (`FileCheckpointStorage`) is pickle-based; kept off for
   comparison runs (sessions are in-process, `--workers 1`).

## Reusing this stack for another app

Build order for a new app on MS Agent Framework (`agent-framework-core` +
`agent-framework-openai`; skip the metapackage — see Versions):

1. **Typed messages + shared state** (crib `domain.py`) — one dataclass per
   routing decision, one mutable state dataclass all executors share.
2. **One Executor per conversation state** (`executors.py`) — `@handler` takes
   the message that enters the state, `@response_handler` takes the user's
   answer; keep the invariant: every path `request_info`s exactly once *or*
   `send_message`s onward — never both, never twice.
3. **Wire the graph** (`workflow_build.py`) —
   `WorkflowBuilder(start_executor=...)` + `add_edge(a, b, condition=...)` on
   message fields; illegal transitions fail at build time.
4. **LLM helpers** (`agents_build.py`) — one wrapper owning `Agent`
   construction, fallback-on-exception, and `model_call` logging; small
   text/JSON-in-prompt calls for classify/extract, a tool-carrying `Agent`
   for the open-ended state.
5. **Tools as state closures** (`tools.py`) — async `@tool` functions over
   the state object, sync store calls via `asyncio.to_thread`,
   deny-by-default when preconditions fail, log every call.
6. **Turn transport** (`handler.py`) — first turn `run(input)`, later turns
   `run(responses={id: text})`; branch on `get_request_info_events()` vs
   `get_outputs()`; track `pending_request_id` per session.
7. **Gates + output guard** — caps/counters in executor code; a whole-turn
   guard (`guard_reply`-style) on the free-generation state's reply before it
   becomes the request_info payload.
8. **Observability** (`app.py`) — `pin_env` the service identity,
   `ENABLE_INSTRUMENTATION=true`, `configure_otel_providers()`; decide
   `ENABLE_SENSITIVE_DATA` up front (unset → no prompt/completion content in
   spans).

**What transfers as-is:** `shared/` (adapter/SSE, JSONL logging + masking,
guards), the `telemetry.pin_env` + `guarded_init` pattern, and the shared-KB
retrieval pattern (`data/kb`) — MAF core has no local RAG primitive, so a
store-backed search tool is the portable shape.

**What to swap:** the executor set + edge conditions (your state machine),
the typed message dataclasses, the tool closures, and the per-state
prompts/schemas from `prompts/`.

**Fit.** This stack pays off when the app *is* a gated state machine:
transitions are graph shape rather than prompt hope, `request_info` is the
cleanest "wait for a human" primitive in the comparison, and the native spans
follow gen_ai semconv with an explicit sensitive-data switch. The costs hit
early: the metapackage's pins clash with a modern FastAPI, replies are
turn-level rather than token-streamed (TTFT ≈ whole-turn latency), and the
one-request_info discipline is unforgiving — request twice or forget a
`@response_handler` and the session desyncs or parks silently.
