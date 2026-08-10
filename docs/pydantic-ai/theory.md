# Riley on Pydantic AI — how it works (theory)

## The framework in one paragraph

Pydantic AI treats an "agent" as a typed function: you declare a Pydantic model
as the output type, register tools as plain Python functions, and the library
turns every model interaction into validated, structured data. Its companion
library pydantic-graph adds a typed state machine on top: nodes are
dataclasses, transitions are the *return type annotations* of their `run()`
methods, and an illegal transition is a type error rather than a runtime
surprise. The philosophy is "Python owns the control flow, the model fills in
typed blanks" — the opposite of frameworks where the LLM decides what happens
next.

## Concept map: business concept → framework primitive

| Business concept | Primitive used | Where |
|---|---|---|
| Call states (GREETING…CLOSING) | `BaseNode` dataclasses in a `pydantic_graph` graph | `graph.py` |
| Legal transitions | `run()` return type annotations (`-> Verification \| Closing`) | `graph.py` |
| State-specific behavior | one `Agent` per state with its own instructions | `agents.py` |
| Turn decisions (confirmed / wrong person / …) | Pydantic output models with `Literal` decision fields | `agents.py` |
| Tools (verify, summary, offers, KB) | `Agent(tools=[...])` functions taking `RunContext[CallDeps]` | `tools.py` |
| Data isolation before verification | tool scoping *by construction* — only the negotiation agent owns debt tools | `agents.py` |
| Attempt/turn caps | plain Python counters in `CallState`, checked in node code | `graph.py` |
| Rule-violating agreements | `ModelRetry` raised from the `record_agreement` tool | `tools.py` |
| Model fallback chain | `FallbackModel(default, larger)` | `agents.py` |
| Turn-taking over HTTP | asyncio-queue `TurnChannel`; the graph runs as one long-lived task | `state.py`, `handler.py` |

## Where determinism lives

The model never counts, never routes, never does math:

- **Routing** — a node reads the typed `decision`/`event` field and returns the
  next node itself. The model proposes a label; Python disposes.
- **Counters** — `verify_attempts` increments inside the `verify_identity`
  tool (deterministic code), `negotiation_turns` in the negotiation node.
  Caps (3 attempts, 6 turns) are `if` statements.
- **Money** — `evaluate_offer` and `record_agreement` delegate to the shared
  store; `record_agreement` re-validates and raises `ModelRetry` on a
  rule-violating deal, so a sweet-talked model literally cannot record one.
- **Cease-contact** — a regex runs on the *raw debtor input* in every node
  before any model call. "Stop calling me" never reaches an LLM.

## Gating and guardrail mechanics

Three independent layers, none prompt-only:

1. **Structural**: the greeting/verification/closing agents have no debt tools
   and their instructions contain no debt figures — early disclosure would
   require inventing data out of thin air.
2. **Typed outputs**: every reply arrives as a validated Pydantic object; the
   `say` string is the only thing a debtor ever hears.
3. **Deterministic output guard**: `guard_reply()` regex-scans each `say`
   (pre-verification disclosure patterns, threat language) and replaces the
   whole reply with a compliant line, logging a `guardrail` event.

The design doc's `pydantic-ai-harness` guard package does not exist on PyPI;
the equivalent is this explicit guard layer (see `deviations.md`).

## Sessions: how a stateless HTTP turn becomes a stateful call

The graph *wants* to own the conversation loop; chat-completions gives us one
request per turn. The bridge: each session spawns one asyncio task running
`graph.run(...)`, and nodes call `await channel.receive_user()` where a CLI
demo would call `input()`. The adapter turn handler drops the new user message
into the inbox and awaits exactly one `Say` on the outbox. A node that ends
the call pushes `Say` + `Final(outcome)` back-to-back; the handler turns
`Final` into the adapter's `TurnDone`. The graph pauses *inside* whatever node
is active — a mid-verification call resumes mid-verification, with no
serialization or replay tricks.

## Streaming & observability

Structured outputs mean the reply text is a field of a JSON object — there is
no token stream of pure prose to forward, so the adapter gets one delta per
turn and flags TTFT as turn-granular. Semantic logging rides the shared
contextvar logger: tools log `tool_call` (with the `verified` convention),
`run_state_agent` logs a `model_call` with token usage and the *served* model
name (which exposes `FallbackModel` escalations), and every node return site
logs a `state_transition`.

## Verdict

**Made easy:** (1) compile-time-ish transition safety — the graph simply has
no edge from GREETING to NEGOTIATION; (2) typed decisions kill an entire class
of "the model said something vaguely affirmative" parsing bugs; (3) tool
scoping by construction is the cleanest disclosure firewall in the repo.

**Made hard:** (1) the turn-channel inversion — pydantic-graph has no native
"pause and resume across requests" primitive, so we run the graph as a
long-lived task; (2) token streaming fights structured outputs — you trade
TTFT for type safety; (3) v2 API churn — the GraphBuilder wiring
(`builder.node()`, start edges, `inputs=`) is documented more by source than
by docs.
