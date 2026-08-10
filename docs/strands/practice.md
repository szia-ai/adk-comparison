# Riley on Strands Agents — build notes (practice)

## Files

```
solutions/strands/
  tools.py    7 tools (incl. confirm_right_party / end_call) + ALLOWED_TOOLS map
  gates.py    PhaseGate, ModelCallLogger, ToolErrorLogger (HookProviders)
  handler.py  per-session Agent registry, prechecks, stream guard
  app.py      port 8103
tests/test_strands_solution.py  offline (fake stream, REAL tools + PhaseGate)
```

## How it fits together

One request crosses six layers, each in its own file: the shared FastAPI
adapter (`shared/adapter.py`, transport + JSONL bookkeeping only) hands the
turn to `StrandsHandler` (`handler.py`), which keeps one **long-lived `Agent`
per session** in an LRU registry; three hook providers — `PhaseGate`,
`ModelCallLogger`, `ToolErrorLogger` (`gates.py`) — sit inside that agent's
loop; the seven tools (`tools.py`) are the only code that touches the shared
store (`data/store.py`) or mutates `agent.state`; every outgoing text delta
passes the shared `StreamGuard` (`shared/guards.py`); and everything feeds
the dual-track logs — JSONL events from handler/hooks/tools, OTel spans from
`StrandsTelemetry` (`app.py`). The concept-to-primitive map is in
`theory.md`; below is what one NEGOTIATION turn actually does.

```mermaid
sequenceDiagram
    participant U as Client
    participant A as Adapter (8103)
    participant H as StrandsHandler
    participant G as Agent + hooks
    participant T as tool / data.store
    U->>A: POST /v1/chat/completions
    A->>H: handle_turn [turn_start]
    H->>H: prechecks: cease-contact, negotiation cap
    H->>G: agent.stream_async(user_text)
    G->>G: model round trip [model_call]
    G->>T: evaluate_offer — PhaseGate allows
    T-->>G: decision [tool_call, state_transition]
    G-->>H: text deltas (data events)
    H->>H: StreamGuard.scan, live verified [guardrail on hit]
    H-->>A: clean deltas
    A-->>U: SSE [first_token/ttft_ms ... turn_end]
```

Bracketed names are JSONL events. A blocked tool never reaches the store:
`PhaseGate` cancels it on `BeforeToolCallEvent` and the cancel string
re-enters the loop as the tool result (logged as `guardrail`).

**Lifecycle**

- **Session start** — first turn for a `session_id`: `_build_agent` composes
  the agent (combined prompt from `build_system_prompt(None)`, `OpenAIModel`
  from shared config, tools, hooks) and seeds `agent.state`:
  `phase=GREETING`, `debtor_id`, `session_id`, `verified=False`,
  `verify_attempts=0`.
- **Per turn** — deterministic prechecks run before any model call (terminal
  replay line, cease-contact regex, negotiation-turn cap); the hooks then
  enforce phase discipline at the tool boundary; the guard scans deltas with
  a **live** `verified` callable because `verify_identity` can flip the flag
  mid-turn — a boolean snapshot would redact the just-verified reply.
- **Terminal** — a tool (or precheck) writes `outcome` into `agent.state`;
  precheck endings speak the shared scripted goodbye, and the handler yields
  `TurnDone(outcome=...)`; any later turn gets the fixed call-ended line.
- **State** — everything lives in `agent.state` plus
  `SlidingWindowConversationManager(40)`, in-process (hence `--workers 1`);
  there is no external session store.

## Versions & API notes

- `strands-agents==1.51.0`. Imports: `from strands import Agent, tool`;
  `from strands.types.tools import ToolContext`; hooks from `strands.hooks`.
- `@tool(context=True)` injects a parameter literally named `tool_context`.
- OpenAI model: `OpenAIModel(client_args={"api_key": ...}, model_id=...,
  params={"reasoning_effort": "low", "max_completion_tokens": ...})` — no AWS
  account needed (the design's Bedrock is optional).
- `BeforeToolCallEvent.cancel_tool = <str>` cancels the call and feeds the
  string back as the tool result.
- Direct tool calls (`agent.tool.confirm_right_party(...)`) are synchronous —
  handy in tests.

## Settings

Combined prompt: `build_system_prompt(None)` (single-agent variant, PROMPT_VERSION 1.0).
`SlidingWindowConversationManager(window_size=40)`. Negotiation-turn counting
in the handler (uniform semantics).

## Runbook

```bash
make strands-backend          # port 8103
make uat SOLUTION=strands
```

## Observability

**JSONL track.** `session_start` now snapshots telemetry status and the
effective `kb_retrieval` mode; `objection_kb_search`'s `tool_call` payload carries
the retrieval label from `data/kb.py` (`shared-vector` here — strands has no
native local KB primitive). No `telemetry_link` events: pure OTel has no
vendor run URL to link to.

**Native telemetry.** Pure OTel: `app.py` calls
`telemetry.pin_env(config, slug="strands")` (pins
`OTEL_SERVICE_NAME=riley-strands` + `riley.solution` resource attrs), then
`StrandsTelemetry().setup_otlp_exporter()` and
`telemetry.attach_context_processor()`; `handler.py` sets per-session
`trace_attributes` (`riley.session_id`, `riley.solution`) on the `Agent`.
Spans carry gen_ai semconv attrs incl. token counts. All wrapped in
`telemetry.guarded_init` — fail-silent, a missing collector never affects a run.

**Watching a run.** `make otel-up` before `make strands-backend`; spans land in
`telemetry/spans.jsonl`. No vendor dashboard exists — to eyeball live, run
`COMPOSE_PROFILES=debug make otel-up` (Jaeger UI at http://localhost:16686,
pick service `riley-strands`) and point `OTEL_EXPORTER_OTLP_ENDPOINT` at
Jaeger's OTLP ingest (`http://localhost:4319`) instead of the collector
(Jaeger is not in the default pipeline).

**PII.** Native spans may carry raw content — local, synthetic sessions only;
the masked JSONL is the only publishable artifact.

Quantitative comparison lives in the notebook's "Native observability"
section; qualitative in `docs/monitoring.md`.

## Gotchas

1. **Tools must be async** to keep `log_event`'s contextvar binding — strands
   runs sync tools in worker threads that may not inherit context.
2. `agent.state` values must be JSON-serializable primitives — store the
   outcome as `str(Outcome.X)`, not the enum.
3. The PhaseGate cancel message doubles as steering — make it name the
   allowed tools, or small models loop retrying the same blocked call.
4. One `Agent` per session, one process (`--workers 1`); the handler's LRU
   eviction caps memory.
5. The design counted negotiation turns on `BeforeInvocationEvent` (model
   invocations ≠ user turns); the shared semantics count user turns in the
   handler instead.

## Reusing this stack for another app

Build order for a new agentic app on Strands, naming the Riley file to crib
from at each step:

1. **Domain logic first, framework-free** — rules, store, fixtures as plain
   Python (`data/rules.py`, `data/store.py`); nothing here imports strands.
2. **One agent, composed prompt** — write the prompt in versioned parts and
   compose the single-agent variant once at startup (`shared/prompts.py`,
   `handler.py::start`).
3. **Typed async tools as the only mutation path** — `@tool(context=True)`;
   every state transition is a side effect on `tool_context.agent.state`
   (`solutions/strands/tools.py`, `_transition`). Keep tools async (gotcha 1).
4. **Hook-based gating** — a per-phase allowlist dict plus one
   `BeforeToolCallEvent` hook that cancels and steers
   (`gates.py::PhaseGate`, `tools.py::ALLOWED_TOOLS`). This generalizes to
   any app whose phases permit different tool subsets: the map is the
   policy, the hook is ten lines.
5. **Observability hooks** — model latency/token deltas and tool exceptions
   (`gates.py::ModelCallLogger`, `ToolErrorLogger`).
6. **Session registry** — one long-lived `Agent` per session id with seeded
   state and LRU eviction (`handler.py::_ensure_session`, `_build_agent`).
7. **Streaming + output guard** — consume `stream_async` `data` events
   through a mid-stream guard before your transport
   (`handler.py::handle_turn`, `shared/guards.py::StreamGuard`).
8. **Telemetry** — `StrandsTelemetry().setup_otlp_exporter()` plus resource
   pinning and per-agent `trace_attributes` (`app.py`, `handler.py`).
9. **Offline tests** — direct synchronous tool calls (`agent.tool.x(...)`)
   plus a faked model stream around REAL tools and gate
   (`tests/test_strands_solution.py`).

**What transfers as-is:** the whole `shared/` layer (adapter, JSONL logging,
guards — framework-free by design); the `HookProvider` trio, minus the
allowlist contents; `trace_attributes` correlation (`riley.session_id` →
your ids); the KB-as-plain-tool pattern (`objection_kb_search` calling a
shared retrieval engine — strands has no native RAG primitive to lock into).

**What to swap:** the prompt parts and composition variant; the tool set and
the `ALLOWED_TOOLS` phase map; the `agent.state` keys seeded in
`_build_agent` (phase/verified/counters → your domain's).

**Fit.** The hooks-first, single-agent model shines when the app is one
conversation needing discipline at boundaries: `cancel_tool` blocks *and*
steers in one line, and the framework surface stays small enough to hold in
your head. It hurts when you want a real graph or FSM primitive — there is
none, so discipline lives in hooks plus handler prechecks, and only review
catches a forgotten gate; multi-stage branching pipelines are better served
elsewhere. Telemetry is pure OTel: spans go wherever OTLP points, but there
is no vendor dashboard or run URL out of the box.
