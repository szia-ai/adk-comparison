# Riley on the OpenAI Agents SDK — how it works (theory)

## The framework in one paragraph

The OpenAI Agents SDK models a multi-agent app as a set of `Agent` objects
that delegate to each other through **handoffs** — special tools that swap
which agent continues the run. There is no graph engine and no declarative
state machine: state lives in a typed context object you pass to
`Runner.run(...)`, and gating comes from which tools each agent owns plus
`is_enabled` predicates on handoffs. The SDK's bet is that "agents + handoffs
+ guardrails + sessions" is a complete architecture; your job is to make the
context object, not the model, the source of truth.

## Concept map: business concept → framework primitive

| Business concept | Primitive used | Where |
|---|---|---|
| Call states | 4 `Agent`s; "current state" = which agent starts the turn | `agents_build.py`, `handler.py` |
| Legal transitions | `handoff(target, is_enabled=<context predicate>)` | `agents_build.py` |
| VERIFICATION→NEGOTIATION gate | `is_enabled=lambda ctx, _: ctx.context.verified` | `agents_build.py` |
| Lockout path | `is_enabled=... verify_attempts >= 3` handoff + handler backstop | `agents_build.py`, `handler.py` |
| Transition audit | `on_handoff` callbacks writing `state_transition` logs | `agents_build.py` |
| Typed call state | `CallContext` dataclass via `RunContextWrapper` | `context.py` |
| Tools | `@function_tool` with `RunContextWrapper[CallContext]` | `tools.py` |
| Injection screen | deterministic `@input_guardrail` (tripwire) | `agents_build.py` |
| Conversation memory | `SQLiteSession` per call (SDK-managed history) | `handler.py` |
| Model fallback | manual rerun with `RunConfig(model=fallback)` on SDK errors | `handler.py` |
| Multi-agent prompt glue | `RECOMMENDED_PROMPT_PREFIX` | `agents_build.py` |

## Where determinism lives

- The **handler** owns the turn loop: it starts every run from the *current
  state's* agent, counts negotiation turns (one per user turn in NEGOTIATION),
  and enforces the 6-turn cap and 3-attempt lockout with scripted closes —
  even if the model never calls a handoff.
- `verify_attempts` increments inside the `verify_identity` tool; the store
  does the comparison.
- `record_agreement` re-validates against the shared store and returns a
  REJECTED string on rule violations — an injected "waive my debt" can't
  produce an agreement row.
- Cease-contact is a regex on raw input before any SDK run.

## Gating and guardrail mechanics

Layered like everywhere else in this repo, but with SDK-native primitives
where they exist: (1) state-scoped tools — the greeting agent literally owns
zero tools; (2) `is_enabled` handoff gates — an unverified run *cannot* reach
the negotiation agent because the transfer tool isn't even visible to the
model; (3) an in-tool `DENIED` check on `get_account_summary` (belt and
braces); (4) a deterministic input guardrail (regex tripwire, cheaper and
fairer than the design's classifier-agent, which would add one model call per
turn); (5) the uniform mid-stream output guard — disclosure/threat regexes run
on the accumulating streamed text and cut the reply with a corrective
sentence.

## Sessions

`SQLiteSession(session_id)` gives the SDK durable per-call history — the
handler never replays transcripts. What the SDK does *not* persist is our
`CallContext`; that lives in the handler's in-process registry, which is why
`--workers 1` matters. The handler also tracks which agent finished the run
(`result.last_agent`) to know where the next turn starts.

## Streaming & observability

`Runner.run_streamed(...)` emits raw response events; the handler forwards
only `ResponseTextDeltaEvent` deltas (tool-call deltas never reach the wire,
so TTFT is honest). `RunHooks.on_llm_end` logs per-round-trip `model_call`
events with token usage; tools log themselves; `on_handoff` callbacks log
transitions. SDK tracing to the OpenAI dashboard stays on by default but is
never read by the analyzer.

## Verdict

**Made easy:** (1) handoffs-with-`is_enabled` are a two-line state gate;
(2) `run_streamed` + typed raw events made honest token TTFT trivial;
(3) `SQLiteSession` removed all history bookkeeping.

**Made hard:** (1) no state machine means the driver must re-derive "current
state" and backstop transitions the model forgets; (2) guardrail exceptions
(`InputGuardrailTripwireTriggered`) as control flow feels inverted; (3) the
fallback rerun had to rollback partially-written session items (`pop_item`)
to avoid duplicated history.
