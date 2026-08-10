# Riley on Strands Agents — how it works (theory)

## The framework in one paragraph

Strands is deliberately model-driven: one `Agent`, one prompt, a bag of tools,
and the model plans the loop. There is no graph, no per-state agent — instead
Strands gives you a **typed hook system** around every step of the agentic
loop (`BeforeToolCallEvent`, `AfterModelCallEvent`, …) and an `agent.state`
key-value store that tools mutate. Discipline is added *around* the model:
our `PhaseGate` hook turns the prompt's described state machine into an
enforced one by cancelling any tool call outside the current phase's
allowlist.

## Concept map: business concept → framework primitive

| Business concept | Primitive | Where |
|---|---|---|
| Call state | `agent.state` (phase/verified/counters), mutated only in tools | `tools.py` |
| The whole persona | the combined single-agent prompt variant | `handler.py` |
| Transitions | tool side-effects (`confirm_right_party`, `verify_identity`, `record_agreement`, `end_call`) | `tools.py` |
| State gating | `PhaseGate` on `BeforeToolCallEvent` + `ALLOWED_TOOLS` map | `gates.py` |
| Blocked-call steering | `event.cancel_tool = "<policy message>"` — fed back to the model | `gates.py` |
| Observability | `ModelCallLogger` (Before/AfterModelCallEvent), `ToolErrorLogger` | `gates.py` |
| Memory | `SlidingWindowConversationManager(40)` per session agent | `handler.py` |
| Model | `OpenAIModel(model_id=DEFAULT_MODEL, params={reasoning_effort, ...})` | `handler.py` |
| Streaming | `agent.stream_async()` `data` events | `handler.py` |

## Where determinism lives

The single-agent design means the model *sees* everything, so enforcement is
at the boundaries: the PhaseGate allowlist (`GREETING: {confirm_right_party,
end_call}` …) makes out-of-phase tools physically uncallable; every state
transition happens inside deterministic tool code; the handler owns the
uniform prechecks (cease-contact regex, 6-turn negotiation cap) and the
mid-stream output guard. `verify_identity` counts its own failed attempts and
locks the call at three. `record_agreement` re-validates against the store —
the gate that matters most is the one in front of the database.

## Sessions & streaming

One `Agent` object per session lives in the handler registry (in-process,
`--workers 1`); its sliding-window manager holds the transcript. Streaming is
the simplest of all eight solutions: `stream_async` yields `{"data": "…"}`
text deltas which flow through the shared `StreamGuard` to the wire — tool
events simply have no `data` key.

## Verdict

**Made easy:** (1) the hook system — `cancel_tool` is a one-line, in-band way
to both block and steer; (2) `agent.state` + tools-as-transitions maps
naturally onto a compliance FSM; (3) trivially clean streaming.

**Made hard:** (1) a single prompt carries all four playbooks, so prompt
discipline (and the PhaseGate) does the work per-state agents get for free
elsewhere; (2) no built-in model fallback chain — and no per-call model
override — so escalation needs a hook that swaps `agent.model`; (3) token
usage isn't uniformly surfaced on `AfterModelCallEvent` across providers.
