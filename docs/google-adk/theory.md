# Riley on Google ADK — how it works (theory)

## The framework in one paragraph

Google's Agent Development Kit organizes everything around a `Runner` that
executes an agent tree against a session service. Agents come in two kinds:
`LlmAgent` (model + instruction + tools) and custom `BaseAgent`s whose
`_run_async_impl` you write yourself. ADK's differentiator for this app is its
**callback lattice** — before/after hooks at the agent, model, and tool level
that can rewrite or veto anything in flight — plus first-class session state
(`tool_context.state`) whose writes become auditable event deltas.

## Concept map: business concept → framework primitive

| Business concept | Primitive | Where |
|---|---|---|
| Call states | 4 `LlmAgent`s | `agent_build.py` |
| Dispatch/transitions | `RileyOrchestrator(BaseAgent)._run_async_impl` on `state["call_state"]` | `agent_build.py` |
| State writes | tools mutating `tool_context.state` (→ session state deltas) | `tools.py` |
| Protected-tool gate | `before_tool_callback` returning an error dict | `guardrails.py` |
| Pre-verification redaction | `after_model_callback` rewriting response parts | `guardrails.py` |
| Model (text mode) | `LiteLlm("openai/gpt-5.4-mini")` — the harmonization override | `agent_build.py` |
| Prompt templating | instruction *provider* callable reading session state | `agent_build.py` |
| Sessions | `InMemorySessionService` (comparison runs) | `handler.py` |
| Streaming | `RunConfig(streaming_mode=SSE)` partial events | `handler.py` |

## Where determinism lives

Three ADK-native layers, none prompt-only: (1) the **orchestrator** — a user
turn reaches exactly the current state's agent, chosen by code from session
state; (2) the **before_tool gate** — `get_account_summary`/`evaluate_offer`/
`record_agreement` return an error dict instead of executing while
`verified=False`, even if a prompt-injected model calls them; (3) the
**after_model redaction** — a regex sweep replaces any pre-verification
disclosure in the response parts themselves. Counters and caps live in tools
and the handler (uniform semantics); the store re-validates agreements.

## Sessions & streaming

`InMemorySessionService` holds per-session state keyed by
app/user/session-id; the handler seeds it with debtor identity at session
creation and reads it back after each run for outcome detection (ADK sessions
are the source of truth, the handler keeps only a terminal/turn-count
mirror). `DatabaseSessionService` (sqlite+aiosqlite) is the durable variant —
documented, not used in comparison runs. Streaming: `event.partial` text
parts are forwarded through the shared guard; `function_call` parts are
skipped so TTFT stays honest; when LiteLLM yields no partials the final
response text goes out as one delta.

## Verdict

**Made easy:** (1) the callback lattice — a hard tool gate and an output
redactor are ~20 lines each, exactly where they belong; (2) tools mutating
session state gives a free transition audit trail; (3) swapping Gemini for
OpenAI was genuinely one line (`LiteLlm`).

**Made hard:** (1) ADK 2.x renamed half its 1.x surface — most tutorials are
wrong, only adk.dev is trustworthy; (2) a custom `BaseAgent` is a pydantic
model, so ad-hoc constructor state needs declared fields (we keep the
orchestrator stateless instead); (3) token usage arrives in Gemini-flavored
fields (`prompt_token_count`) even via LiteLLM, needing a mapping shim.
