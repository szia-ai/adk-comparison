# Riley on Haystack — build notes (practice)

## Files

```
solutions/haystack/
  session.py       CallSession + apply_transition (the LLM-free TransitionEngine)
  tools.py         6 tools; inputs_from_state injects the session dict
  agents_build.py  negotiation Agent (fallback chain) + classifier/extractor helpers
  handler.py       phase dispatch, streaming_callback→queue bridge, scripted lines
  app.py           port 8108
tests/test_haystack_solution.py  offline (agent faked; TransitionEngine real)
```

## How it fits together

Every turn crosses the same layers: the shared adapter (`shared/adapter.py`,
mounted by `app.py` on 8108) speaks OpenAI-compatible SSE and emits the
transport JSONL events; `HaystackHandler.handle_turn`'s plain-`if` phase
dispatch replaces the design's ConditionalRouter pipeline. Scripted phases
(GREETING/VERIFICATION) answer directly around classifier/extractor calls;
only NEGOTIATION runs the haystack `Agent` (`agents_build.py`) — `@tool`
functions with `inputs_from_state` (`tools.py`) hitting the shared store, on
a `FallbackChatGenerator` chain. The LLM-free TransitionEngine
(`session.py:apply_transition`) alone decides phase moves, every streamed
delta passes the shared `StreamGuard` before the wire, and both observability
tracks hang off this one path — `log_event` JSONL plus haystack spans routed
to OTel through the `RileyOtelTracer` bridge (`telemetry.py`).

```mermaid
sequenceDiagram
  participant U as user
  participant A as shared adapter (port 8108)
  participant H as handler.py
  participant AG as Agent + fallback chain
  participant T as tools.py / data store
  U->>A: user text (POST /v1/chat/completions)
  A->>H: handle_turn picks phase — logs turn_start
  Note over H: GREETING/VERIFICATION answer with scripted lines —<br/>NEGOTIATION runs the Agent
  H->>AG: run_async(messages, session=state dict)
  AG-->>H: streaming_callback → asyncio.Queue
  H-->>A: StreamGuard.scan → SSE deltas — logs first_token
  AG->>T: tool call (inputs_from_state injects session)
  T-->>AG: store result — logs tool_call (+ retrieval label on KB)
  Note over AG: exit_conditions end the loop (terminal tool or plain text)
  H->>H: apply_transition → next phase — logs model_call (+ state_transition)
  H-->>A: TurnDone(outcome) — logs outcome + turn_end
```

**Lifecycle.**
- **Session start** — `_ensure_session` creates a `_SessionEntry`
  (`CallSession` dataclass + plain `ChatMessage` history) in the handler's
  in-process `OrderedDict` (LRU cap 256; `--workers 1` makes it the whole
  session store); the adapter logs `session_start` (settings + telemetry
  snapshot); the first turn yields the scripted opener with zero model calls.
- **Per negotiation turn** — the handler builds a *fresh* `session_state`
  dict (`debtor_id`, `session_id`, `verified`, `events`) from `CallSession`,
  passed as a `run_async` kwarg into `state_schema["session"]`. Tools READ it
  via `inputs_from_state` but WRITE through the handler-bound contextvar
  channel (`bind_turn_session`/`_writable_session`, injected dict as last
  resort): the Agent's State wrapper may hand tools a copy — gotcha 1's
  live-verification point. The handler then copies `agreement` back onto
  `CallSession` and feeds a `StepResult` to `apply_transition`.
- **Terminal** — `apply_transition` sets `phase="DONE"` plus an outcome; the
  handler marks the entry terminal, adds the scripted goodbye only if the
  agent didn't already speak, and yields `TurnDone(outcome)`; every later turn
  short-circuits to the call-ended line.
- **Where state lives** — durable facts (debtors, policy, agreements) in the
  shared store (`data/store`); conversational state in process memory only.
- **FallbackChatGenerator** — any exception from the default generator falls
  through to the larger model mid-loop, invisible to the stream (same tools,
  same callback); the agent result surfaces neither usage nor the winning
  generator, so `model_call` logs the configured default and `None` tokens.

## Versions & API notes

- `haystack-ai==3.0.0` (released 2026-07-20 — expect churn; check the 3.0
  component-relocation table on any import error).
- `Agent(..., state_schema={"session": {"type": dict}})`; extra state is
  passed as `run_async(messages, session=...)` kwargs.
- `@tool(inputs_from_state={"session": "session"})` — 3.0 requires the
  explicit mapping; tools no longer auto-read same-named state keys.
- `FallbackChatGenerator(chat_generators=[...])` escalates on any exception.
- `run_async` result: take the last message with `.text` from
  `result["messages"]` (fallback to `"replies"`).

## Settings

Default model + fallback from shared config via `generation_kwargs`
(`max_completion_tokens`, `reasoning_effort`, optional temperature).
PROMPT_VERSION 1.0 (negotiation playbook + aux prompts). Sessions in-process
(`--workers 1`).

## Runbook

```bash
make haystack-backend         # port 8108
make uat SOLUTION=haystack
```

## Observability

- **JSONL track**: `session_start` now snapshots telemetry status +
  `kb_retrieval`; `objection_kb_search` `tool_call` events carry the
  `retrieval` label (`native-vector` = `InMemoryDocumentStore` + OpenAI
  embedders + `InMemoryEmbeddingRetriever` top_k=2; degrades to
  `shared-vector`/`keyword` via the shared engine). No `telemetry_link` emitted here — span↔JSONL correlation
  rides the `riley.session_id/turn_id` attrs instead.
- **Native telemetry**: haystack's Tracer protocol — 3.0 ships **no** OTel
  tracer, so `solutions/haystack/telemetry.py` implements
  `RileyOtelTracer`/`RileyOtelSpan` and `app.py` installs it via
  `haystack.tracing.enable_tracing(...)` inside `telemetry.guarded_init`
  (fail-silent; a missing collector never affects a run). Spans carry
  `riley.bridge=true` so the comparison doesn't overcredit.
- **Watching a run**: `make otel-up` *before* `make haystack-backend`; spans
  land in `telemetry/spans.jsonl`. `COMPOSE_PROFILES=debug make otel-up` also
  starts Jaeger at http://localhost:16686 — pick the `riley-haystack` service.
  Point `OTEL_EXPORTER_OTLP_ENDPOINT` at `http://localhost:4319` (Jaeger) only when
  eyeballing live; the file pipeline is the default.
- **Flagship dashboard**: none wired (`cloud_sinks=[]`). A Langfuse
  integration exists upstream but is skipped here — no key in `.env`, no
  extra dependency.
- **PII**: native spans/dashboards may carry raw content — keep them
  local/synthetic-data only (`HAYSTACK_CONTENT_TRACING_ENABLED` stays unset,
  see gotcha 2); the masked JSONL is the only publishable artifact.

Quantitative comparison lives in the notebook's "Native observability"
section; qualitative in `docs/monitoring.md`.

## Gotchas / live-verification points

1. **State-dict mutation propagation**: tools mutate the injected `session`
   dict (agreement/events). Offline tests fake the agent, so verify on the
   first live UAT run that mutations survive the Agent's state wrapper — if
   they don't, switch the tools to `outputs_to_state` declarations.
2. `HAYSTACK_CONTENT_TRACING_ENABLED` stays **unset** — content tracing ON is
   haystack's default posture in the design docs but conflicts with the
   repo's masking-first policy.
3. Tool-call chunks in `streaming_callback` have empty `content` — filter on
   truthiness, or JSON noise leaks into the reply.
4. The scripted opener/ask/mismatch lines keep pre-verification turns
   generative-free; only classifier/extractor calls run there.

## Reusing this stack for another app

Build order for a new agentic app on haystack 3.x, with the Riley file to
crib from at each step:

1. **State first** — a plain dataclass + pure transition function
   (`session.py`), plus the dict shape the Agent will carry (`session_state`
   in `handler.py:_run_negotiation`). Haystack has no session primitive.
2. **Tools** — `@tool` functions (`tools.py`); anything the model must never
   fill arrives via `@tool(inputs_from_state={"session": "session"})`. For
   WRITES, declare `outputs_to_state` or copy the `bind_turn_session` channel
   — don't count on in-place mutation of the injected dict.
3. **One Agent per LLM-driven phase** (`agents_build.py`):
   `state_schema={"session": {"type": dict}}`, `exit_conditions` naming every
   terminal tool plus `"text"`, and a `max_agent_steps` cap.
4. **Deterministic router outside the agent** — a handler dispatching on
   phase (`handler.py:handle_turn`); scripted/cheap phases answer directly,
   only reasoning phases pay for an Agent run.
5. **Generator fallback** — default + larger model in `FallbackChatGenerator`;
   shared settings mapped once (`agents_build.py:_generation_kwargs`).
6. **Streaming bridge** — `streaming_callback` → `asyncio.Queue` → transport:
   agent run in a task, queue always terminated in `finally`, empty-content
   tool chunks filtered (`handler.py:_run_negotiation`).
7. **Tracer adapter** — 3.0 ships no OTel tracer: crib `telemetry.py`
   (`RileyOtelTracer`, ~60 lines), installed via
   `haystack.tracing.enable_tracing` in a fail-silent hook (`app.py`).
8. **Content-tracing decision** — leave `HAYSTACK_CONTENT_TRACING_ENABLED`
   unset unless raw prompts/replies in spans fit your privacy posture.
9. **Offline tests** — fake the Agent, test the transition function for real
   (`tests/test_haystack_solution.py`), and keep a written list of what still
   needs live verification (state propagation was ours).

**What transfers as-is** — `shared/` (OpenAI-compatible SSE adapter, masked
JSONL logging, `StreamGuard`/`guard_reply`); `telemetry.py`'s
`RileyOtelTracer` (app-agnostic for any haystack 3.0 process); the KB pattern
in `tools.py` — `OpenAIDocumentEmbedder` → `InMemoryDocumentStore` +
`InMemoryEmbeddingRetriever` built lazily, with the query-embedder → retriever
chain composed *inside* a plain `@tool` because `ComponentTool` wraps exactly
one component and can't chain the two — plus its degrade-to-keyword fallback.

**What to swap** — the state keys (`CallSession` fields, the `session_state`
dict, the `inputs_from_state` mappings); the six store-backed tools; the
phase set (dispatch branches in `handler.py`, rules in `session.py`); the
prompts (`prompts/` playbook + aux) and the `exit_conditions` list.

**Fit** — haystack shines where the app is retrieval- or tool-loop-shaped:
`inputs_from_state` is the cleanest privileged-data injection in this repo,
`exit_conditions` stop the loop exactly at compliance-relevant tools, and the
built-in fallback chain is unique among the eight code frameworks. It is not
conversation-first: session store, state machine, streaming bridge and (at
3.0) OTel tracer are all hand-written here, and the State wrapper's copy
semantics plus `ComponentTool`'s one-component limit both cost workarounds.
Pick it when pipelines/RAG are the core and the conversation shell is thin —
and expect to own that shell.
