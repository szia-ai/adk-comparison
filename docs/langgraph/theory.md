# Riley on LangGraph — how it works (theory)

## The framework in one paragraph

LangGraph is a checkpointed state machine for LLM apps: you declare a typed
state (`TypedDict` with reducers), add nodes (plain async functions), and let
each node return a `Command(update=…, goto=…)`. Its two killer primitives for
a compliance-critical call flow are **`interrupt()`** — pause the graph
mid-run, durably, until the next user input arrives — and the
**checkpointer**, which persists the paused state per `thread_id`. The LLM
appears only where a node explicitly invokes one; everything else is Python.

## Concept map: business concept → framework primitive

| Business concept | Primitive | Where |
|---|---|---|
| Call state | `RileyState(TypedDict)` + `add_messages` reducer | `state.py` |
| Turn boundary | `interrupt(reply)` in the `await_debtor` node | `nodes.py` |
| Turn durability | `AsyncSqliteSaver` checkpointer, `thread_id` = session | `handler.py` |
| Transitions | `Command(goto=...)` returns; a deterministic `router` node | `nodes.py` |
| Right-party check | structured-output classifier (`GreetingIntent`) + scripted replies | `nodes.py` |
| Identity intake | structured-output extractor (`IdentityFields`) + store verify in code | `nodes.py` |
| Negotiation | `create_agent` (langchain agent) with 6 store-backed tools | `nodes.py`, `tools.py` |
| Tool context | `ContextVar[ToolCallContext]` bound around the agent call | `state.py` |
| Model fallback | `ModelFallbackMiddleware(larger_model)` on the agent | `nodes.py` |
| Caps / counters | node code (`verify_attempts`, `negotiation_turns`) | `nodes.py` |

## Where determinism lives — the "scripted firewall"

This solution has the strongest pre-verification isolation in the repo:
GREETING and VERIFICATION never call a free-text LLM. The classifier and
extractor produce *labels and fields*, and every user-facing reply in those
phases is a fixed string. A disclosure before verification is not merely
guarded against — there is no generative channel for it to happen through.
The price: one extra structured model call per pre-verification turn, and the
canonical playbook prompts are only partially exercised (see deviations).

Verification itself is `store.verify_identity` called from node code — the
LLM only extracts fields, never judges correctness. Attempts, unclear-greeting
caps, the 6-turn negotiation cap, and cease-contact (regex in the router)
are all plain Python.

## Sessions

`thread_id = session_id` and the SQLite checkpointer make the paused graph the
session store: turn N ends inside `await_debtor`'s `interrupt()`, turn N+1
resumes with `Command(resume=user_text)`. The handler keeps only a tiny mirror
(verified flag for the stream guard, terminal flag); killing and restarting
the backend keeps conversations resumable — the one solution here where that's
true by construction.

## Streaming & observability

`graph.astream(..., stream_mode=["messages", "updates"])` multiplexes two
feeds: `messages` yields token chunks from any chat model run inside a node —
filtered to the negotiation node and to chunks without `tool_call_chunks`, so
only real prose streams; `updates` carries node state deltas and the
`__interrupt__` payload, which doubles as the scripted turns' full reply.
Logging: classifier/extractor calls log `model_call` with usage from
`usage_metadata`; the negotiation node logs the *served* model name from
`response_metadata` (exposing middleware fallbacks); the in-code verify logs
the standard `verify_identity` tool_call convention.

## Verdict

**Made easy:** (1) `interrupt()` + checkpointer is the cleanest turn-taking
model of all eight frameworks — pause exactly where you are, resume later,
survive restarts; (2) scripted nodes make the disclosure ban structural;
(3) `stream_mode` multiplexing gave token streaming and control data in one
loop.

**Made hard:** (1) tools can't see graph state directly — call identity had
to ride a contextvar bound around the agent invocation; (2) two LLM
abstraction layers (langgraph nodes + langchain agent middleware) mean two
places to configure models; (3) the `updates`/`__interrupt__` payload shape is
underdocumented — worth pinning with tests.
