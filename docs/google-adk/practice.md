# Riley on Google ADK — build notes (practice)

## Files

```
solutions/google_adk/
  tools.py       8 store-backed tools mutating tool_context.state
  guardrails.py  gate_protected_tools (before_tool) + redact_predisclosure (after_model)
  agent_build.py 4 LlmAgents + RileyOrchestrator(BaseAgent) + LiteLlm wiring
  handler.py     Runner.run_async per turn, SSE partials, outcome from session state
  app.py         port 8105
tests/test_google_adk_solution.py  offline (tools/gates/redaction/prechecks)
```

## How it fits together

One turn crosses thin, single-purpose layers: the shared adapter
(`shared/adapter.py` — transport plus the JSONL frame:
`session_start`/`turn_start`/`first_token`/`outcome`/`turn_end`) →
`handler.py` (session seeding, scripted prechecks, event loop, outcome
detection) → ADK `Runner` + `InMemorySessionService` →
`RileyOrchestrator` dispatching exactly one of four `LlmAgent`s on
`openai/gpt-5.4-mini` via `LiteLlm` → the `guardrails.py` callbacks as
the in-loop policy seam (`before_tool` vetoes protected tools,
`after_model` redacts on greeting/verification) → `tools.py` hitting the
shared store off-thread → `StreamGuard` on every outgoing delta →
dual-track logs (`app.py`'s env-driven OTel spans beside the JSONL).

One NEGOTIATION turn (▸ = JSONL event; `model_call` comes from the handler, not a callback):

```mermaid
sequenceDiagram
  participant U as Client (SSE)
  participant A as shared adapter
  participant H as handler.py
  participant R as Runner (orchestrator → riley_negotiation · LiteLlm)
  participant T as tools.py → data/ store
  U->>A: POST /v1/chat/completions
  A->>H: handle_turn() ▸ turn_start
  H->>R: run_async(new_message, StreamingMode.SSE)
  R->>R: model emits function_call ▸ before_tool gate (unverified → error dict ▸ guardrail)
  R->>T: evaluate_offer(...) via to_thread ▸ tool_call (+ state_transition on phase change)
  T-->>R: decision dict → tool_context.state delta
  R-->>H: partial text events (function_call parts skipped)
  H->>H: StreamGuard.scan — live verified lookup per delta
  H-->>A: content deltas ▸ first_token (ttft_ms)
  H->>H: last usage_metadata ▸ model_call, then re-read session state
  H-->>A: TurnDone(outcome) when state carries one ▸ outcome, turn_end
  A-->>U: SSE chunks + [DONE]
```

Lifecycle:

- **Session start** — first turn: the handler creates the ADK session
  (after a `get_session` existence check) seeded with
  `call_state="GREETING"`, debtor identity, `verified=False`,
  `verify_attempts=0`; the adapter emits `session_start` (settings).
- **Per turn** — prechecks before any model spend (terminal replay,
  cease-contact match, negotiation turn cap → scripted goodbye +
  `TurnDone`), then exactly one `runner.run_async(...)`: the orchestrator
  picks the current state's agent, callbacks enforce discipline in-loop,
  the handler consumes events — `partial` text, `actions.state_delta`
  (flips the guard's live `verified` mid-turn so a just-verified reply
  isn't falsely redacted), `usage_metadata` (Gemini-named token fields).
- **Terminal** — after the stream the handler re-reads session state: a
  tool-written `outcome` (agreement / wrong person / cease contact /
  human follow-up) or the verify-lockout check (appends the scripted
  lockout line) yields `TurnDone(outcome)`; the mirror goes terminal so
  later turns never reach the model.
- **Where state lives** — ADK session state in the in-process
  `InMemorySessionService`, written only by tools (`tool_context.state`);
  the handler's `OrderedDict` mirror (cap 512) is bookkeeping, not truth.
  Restarts forget sessions — `DatabaseSessionService` is the durable
  swap (theory.md).

## Versions & API notes

- `google-adk==2.6.3` (+ `litellm==1.96.0`, `aiosqlite` pinned repo-wide).
- Docs live at adk.dev; 1.x-era tutorials do not match 2.x imports.
- `Runner(app_name=..., agent=root, session_service=...)`;
  `runner.run_async(user_id=..., session_id=..., new_message=types.Content,
  run_config=RunConfig(streaming_mode=StreamingMode.SSE))`.
- `before_tool_callback(tool, args, tool_context)` returning a dict
  short-circuits the tool; `after_model_callback(callback_context,
  llm_response)` may mutate response parts in place.
- `instruction` accepts a provider callable — used to inject `{debtor_name}`
  from session state so the canonical prompt text stays verbatim.
- Custom agents subclass `BaseAgent` and implement `_run_async_impl(ctx)`
  yielding events; sub-agents are invoked with `agent.run_async(ctx)`.

## Settings

Text model: `LiteLlm(model="openai/gpt-5.4-mini", reasoning_effort=low,
max_completion_tokens=...)` — the harmonization override; Gemini only in
voice (phase 5, the allowed exception). Sessions: `InMemorySessionService`.
PROMPT_VERSION 1.0.

## Runbook

```bash
make google-adk-backend       # port 8105 (needs OPENAI_API_KEY only)
make uat SOLUTION=google-adk
```

## Observability

**JSONL (comparison source).** `session_start` now snapshots telemetry
status + `kb_retrieval`; `objection_kb_search` tool_call events carry the
retrieval label from `data/kb.search_objections_shared` (ADK's native RAG
is Vertex-only, so the shared engine is used — no `telemetry_link` events
here, there is no cloud trace to link).

**Native telemetry.** ADK is env-driven OTel: `app.py` calls
`telemetry.pin_env(config, slug="google-adk")` (pins
`OTEL_SERVICE_NAME=riley-google-adk`), sets
`OTEL_EXPORTER_OTLP_TRACES_ENDPOINT`, then
`google.adk.telemetry.setup.maybe_set_otel_providers()` +
`telemetry.attach_context_processor()` for the `riley.*` correlation attrs.
Wrapped in `telemetry.guarded_init` — a missing collector never affects a
run. Span-content flags stay off (ADK default); token attrs use the
Gemini-flavored `gen_ai` fields even via LiteLLM (Gotcha 4).

**Watching a run.** `make otel-up` before `make google-adk-backend`; spans
land in `telemetry/spans.jsonl`. `COMPOSE_PROFILES=debug make otel-up` also
starts Jaeger at http://localhost:16686 — pick the `riley-google-adk`
service; point the backend at Jaeger's OTLP ingest
(`OTEL_EXPORTER_OTLP_ENDPOINT=http://localhost:4319`) only if eyeballing live. Cloud
Trace / `adk web` dashboards are out of scope here (no key in `.env`
activates one) — the Jaeger debug profile is the dashboard for this slug.

**PII.** Native spans/dashboards may carry raw content — keep them local
and use synthetic sessions only; the masked JSONL is the only publishable
artifact. Quantitative comparison lives in the notebook's "Native
observability" section; qualitative in `docs/monitoring.md`.

## Gotchas

1. **State writes only through `tool_context.state`** — writing session state
   anywhere else bypasses ADK's event/delta bookkeeping.
2. The orchestrator must **not** rely on sub-agent auto-transfer — set
   `disallow_transfer_to_parent/peers=True` or the LLM can hijack routing.
3. LiteLLM + SSE: partial events may or may not appear depending on the
   provider; the handler falls back to the final response text when no
   partials arrived (guard against double-yield via the accumulated check).
4. Usage metadata uses Gemini field names (`prompt_token_count`,
   `candidates_token_count`) even for OpenAI-via-LiteLLM.
5. `InMemorySessionService.get_session` is async in 2.x (it wasn't in 1.x).

## Reusing this stack for another app

Build order for a fresh app on google-adk (crib the named Riley file):

1. **Agent tree + instructions** — one `LlmAgent` per phase plus a custom
   `BaseAgent` whose `_run_async_impl` picks the sub-agent from session
   state (`disallow_transfer_to_parent/peers=True` so the model can't
   reroute); instructions as provider callables (`agent_build.py`).
2. **Tools** — plain async functions taking `tool_context: ToolContext`;
   state writes only via `tool_context.state` (auditable deltas);
   per-phase tool lists plus a `PROTECTED_TOOLS` set; blocking I/O behind
   `asyncio.to_thread` (`tools.py`).
3. **Callbacks as the policy layer** — a `before_tool_callback` returning
   a dict short-circuits the tool: that one pattern generalizes to auth
   gates, rate limits, approval holds; `after_model_callback` mutates
   response parts. Both must fail safe (`guardrails.py`).
4. **Session service** — `InMemorySessionService` for dev/eval,
   `DatabaseSessionService` (sqlite+aiosqlite) for durability; seed
   initial state at `create_session` (`handler.py`).
5. **Model wiring** — non-Gemini models via `LiteLlm("provider/model",
   reasoning_effort=..., max_completion_tokens=...)`, one instance shared
   by all agents (`_model` in `agent_build.py`).
6. **Event-stream handling** — `Runner.run_async` with
   `RunConfig(streaming_mode=StreamingMode.SSE)`: skip `function_call`
   parts, forward `partial` text, watch `actions.state_delta`, keep the
   last `usage_metadata`, fall back to the final text when no partials
   arrive; keep scripted/deterministic turns in handler prechecks so they
   never spend tokens (`handle_turn` in `handler.py`).
7. **Telemetry env setup** — ADK's OTel is env-driven: pin
   `OTEL_SERVICE_NAME` + `OTEL_EXPORTER_OTLP_TRACES_ENDPOINT`, then
   `maybe_set_otel_providers()` inside a fail-silent guard (`app.py`).

**What transfers as-is.** All of `shared/`: the OpenAI-compatible SSE
adapter with the dual-track JSONL frame, `StreamGuard` + scripted
goodbyes + the cease-contact precheck, `telemetry.pin_env`/`guarded_init`
service identity. Also the KB pattern — ADK's RAG is Vertex-only, so a
plain tool over shared retrieval (`objection_kb_search`) is the portable
shape.

**What to swap.** Agent hierarchy and dispatch map; the tool set and
which tools count as protected; callback predicates (gate condition,
redaction regex); prompts under `prompts/`; the handler's outcome
vocabulary and terminal rules — all domain, no framework surgery.

**Fit.** The callback lattice is the honest reason to pick ADK:
veto-a-tool and rewrite-the-output are code-level hooks exactly where
policy belongs, and they bind regardless of what the model decides. Off
GCP you run the framework at arm's length — RAG and dashboards are
Vertex/Cloud-Trace-bound (here: shared KB engine + Jaeger), token usage
stays Gemini-shaped even through LiteLLM, and the 1.x→2.x rename churn
means only adk.dev is trustworthy. Worth it when enforceable in-band
policy hooks matter more than the managed-Google extras you won't get
locally.
