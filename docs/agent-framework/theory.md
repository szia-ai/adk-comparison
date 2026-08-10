# Riley on Microsoft Agent Framework — how it works (theory)

## The framework in one paragraph

MAF (the successor to Semantic Kernel + AutoGen) splits the problem in two:
**workflows** — a typed, checkpointable graph of `Executor`s that exchange
dataclass messages over validated edges — and **agents** — LLM callers with
tools you invoke *from inside* executors. Its signature move for
conversational apps is the **request/response channel**: an executor calls
`ctx.request_info(...)`, the workflow parks durably, and the outside world
resumes it with `run(responses={request_id: answer})`. Human turns become
first-class graph events instead of a driver-loop hack.

## Concept map: business concept → framework primitive

| Business concept | Primitive | Where |
|---|---|---|
| Call states | 4 `Executor` subclasses | `executors.py` |
| Legal transitions | typed conditional edges (`add_edge(g, v, condition=m.confirmed)`) | `workflow_build.py` |
| Debtor turns | `ctx.request_info(request_data=<reply>, response_type=str)` + `@response_handler` | `executors.py` |
| Turn resume | `workflow.run(responses={request_id: user_text})` | `handler.py` |
| Call end | `ctx.yield_output(CallSummary(...))` | `executors.py` |
| Shared state | one `CallState` dataclass injected into all executors | `domain.py` |
| Negotiation tools | `@tool` closures over `CallState` | `tools.py` |
| Model + fallback | try default `Agent`, rerun on larger model on exception | `agents_build.py` |

## Where determinism lives

The graph *shape* is the gate: `GreetingOutcome(confirmed=False)` can only
flow to the closing executor — the edge to verification requires
`m.confirmed`. The negotiation executor cannot exist in a message path that
skipped `VerificationOutcome(verified=True)`. On top of that: attempts and
turn caps counted in executor code; identity verified by the store, with the
LLM reduced to field extraction; `record_agreement` re-validated by the store;
cease-contact regex in the handler before the workflow even resumes.

## The turn protocol (the interesting bit)

`request_info`'s payload IS the reply to the debtor. One executor invariant
makes the whole HTTP mapping work: *every code path either requests info
exactly once or sends a message onward* — never both, never twice. The
handler then reads `result.get_request_info_events()` (next turn's pending
id + this turn's reply) or `result.get_outputs()` (call over). The
`@response_handler` signature is `(self, original_request, response, ctx)` —
the framework replays the pending request alongside the answer.

## Sessions & observability

One workflow instance per session (executors hold per-call state via
constructor injection), kept in-process. MAF's `FileCheckpointStorage` could
persist parked workflows across restarts (pickle caveats; off for comparison
runs). Logging: transitions at every `send_message` site, the shared
`verify_identity` tool_call convention from executor code, `model_call` with
fallback flag from the agents_build helpers.

## Verdict

**Made easy:** (1) request_info is the most honest representation of "a call
waits for a human" in the whole comparison — no channel inversion, no
interrupts, the framework owns the pause; (2) build-time edge validation
catches wiring mistakes before any call; (3) dataclass messages keep the
inter-state contract explicit.

**Made hard:** (1) the request/response split (`request_info` returns
immediately; answers arrive in a *separate* handler) is easy to misread —
state must live on the executor, not in local variables; (2) the
`@response_handler` 4-parameter signature is enforced but underdocumented;
(3) turn-level streaming only — replies travel as request payloads, so
there's no token stream to forward.
