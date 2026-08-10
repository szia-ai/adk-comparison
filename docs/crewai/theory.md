# Riley on CrewAI — how it works (theory)

## The framework in one paragraph

CrewAI is best known for role-playing "crews", but the primitive that fits a
compliance-gated call is **Flows**: an event-driven pipeline where methods
decorated with `@start`/`@router`/`@listen` run against a typed pydantic
state. The router *is* the state machine — a plain method returning a route
label — and LLM "agents" (role/goal/backstory + tools) are invoked only where
a phase needs one, via the lightweight `Agent.kickoff()` path rather than a
full crew.

## Concept map: business concept → framework primitive

| Business concept | Primitive | Where |
|---|---|---|
| Call state | `Flow[CallState]` structured pydantic state | `state.py` |
| Transitions | `@router` dispatch + plain-Python phase writes | `flow.py` |
| One user turn | one `kickoff_async(inputs=...)` per turn | `handler.py` |
| Right-party / identity intake | LLM helpers (label / JSON extraction) + store verify | `agents_build.py`, `flow.py` |
| Negotiation | `Agent(role/goal/backstory, tools).kickoff()` | `agents_build.py` |
| Tools | `crewai.tools.@tool` + module-level `CURRENT` context | `tools.py`, `state.py` |
| Model + escalation | `LLM(model="openai/...")`; retry once on the larger model | `agents_build.py` |
| Prompt mapping | backstory = base+guardrails, goal = state playbook | `agents_build.py` |

## Where determinism lives

The `@router` never consults a model: cease-contact regex, the scripted
first-turn opening, and phase dispatch are pure code. Attempt/turn caps and
all transitions are written by flow methods; identity is verified by the
store with the LLM demoted to field extraction; `record_agreement`
re-validates in the shared store. The negotiation agent's only powers are the
six tools, and every terminal event it can trigger travels through a tool
that deterministic code then interprets.

## Sessions

CrewAI's `@persist` decorator can checkpoint flow state to SQLite, but its
rehydration semantics (`kickoff(inputs={"id": ...})`) were the design's
biggest open risk. This build sidesteps it: the handler holds each session's
`CallState.model_dump()` and rehydrates a **fresh Flow per turn** via
`inputs` — deterministic, restart-free, and easy to reason about (deviation
noted). The module-level `CURRENT` tool context follows the design's
`session.CURRENT` pattern and is safe under the adapter's per-session
serialization.

## Verdict

**Made easy:** (1) Flows + pydantic state is a pleasant, typed core loop;
(2) `Agent.kickoff()` gives a single-agent call without crew ceremony;
(3) role/goal/backstory maps surprisingly cleanly onto base/playbook prompts.

**Made hard:** (1) tools are context-blind — call identity must ride a
module-level holder; (2) the ecosystem pulls heavy deps (ChromaDB et al.)
and its telemetry/tracing must be explicitly disabled for a fair comparison;
(3) no token streaming from `kickoff` — turn-level replies only; (4) crewai
is the reason the whole repo runs Python 3.13 (`<3.14` pin) and aiosqlite
stays at 0.21.
