# Riley on Haystack — how it works (theory)

## The framework in one paragraph

Haystack 3.0 grew an `Agent` component on top of its pipeline heritage: a
chat generator, a tool list, `exit_conditions` that stop the loop right after
a named tool fires, and an explicit state schema whose values are injected
into tools via `inputs_from_state` — the model never sees call identity at
all. Around that, this build keeps the design's most distinctive idea: a
**plain-Python `TransitionEngine`** — the state machine is a pure function of
(session, step result), unit-testable with zero framework imports.

## Concept map: business concept → framework primitive

| Business concept | Primitive | Where |
|---|---|---|
| Call state | `CallSession` dataclass (no framework session store) | `session.py` |
| Transitions | `apply_transition(session, StepResult)` — LLM-free | `session.py` |
| Negotiation | `Agent(chat_generator, tools, exit_conditions, state_schema)` | `agents_build.py` |
| Call identity in tools | `@tool(inputs_from_state={"session": "session"})` | `tools.py` |
| Loop stopping | `exit_conditions=[record_agreement, request_human_followup, log_cease_contact, "text"]` | `agents_build.py` |
| Model fallback | `FallbackChatGenerator([default, larger])` | `agents_build.py` |
| Token streaming | `streaming_callback` → asyncio.Queue bridge | `handler.py` |
| Right-party / identity intake | bare `OpenAIChatGenerator` + aux prompts | `agents_build.py` |

## Where determinism lives

The `TransitionEngine` is the whole state machine in ~60 lines of ifs — every
cap (3 attempts, 6 turns, unclear/stall limits) and every terminal outcome is
decided there from observed facts (`StepResult`), never by the model. The
"disclosure firewall" is structural: only the negotiation agent has debt
tools, `get_account_summary` re-checks `verified` inside the tool, and the
pre-verification turns are scripted lines around classifier/extractor calls.

## Sessions & streaming

No framework session store exists, and that's the point: `CallSession` lives
in the handler, the negotiation transcript is a plain `ChatMessage` list, and
nothing needs serializing. Streaming rides `streaming_callback`: the agent
run happens in a task, chunks flow through an asyncio queue and the shared
StreamGuard to the wire; tool-call chunks carry no content, so TTFT is
honest. The fallback chain is invisible to the caller — the same callback
streams whichever generator succeeded.

## Verdict

**Made easy:** (1) `inputs_from_state` is the cleanest call-identity
injection in the repo — tools simply declare what they need; (2)
`exit_conditions` bound the agent loop exactly at the compliance-relevant
tools; (3) `FallbackChatGenerator` is the only *built-in, provider-agnostic*
fallback chain among the eight frameworks.

**Made hard:** (1) 3.0 is weeks old — the ConditionalRouter pipeline from the
design was dropped in favor of its own documented fallback (direct dispatch)
to dodge churn; (2) whether tool mutations of the injected state dict
propagate back reliably needs live verification (flagged in practice.md);
(3) usage metadata isn't surfaced through the agent result uniformly, so
negotiation token counts are logged as unavailable.
