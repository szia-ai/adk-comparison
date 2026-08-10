# Building Riley on Dify — step-by-step guide

You build a **Chatflow** in Dify's canvas; the repo supplies the stack, a
local HTTP tools API backed by the shared store, the prompts, and the proxy.
Export the DSL YAML to `solutions/dify/` after meaningful changes.

## 1. What you'll build

Chatflow `riley-collections`: conversation variables hold the state machine
(`current_state`, `verify_attempts`, `negotiation_turns`, `outcome`, …),
IF/ELSE + Variable Assigner nodes move it, an Agent node with Custom Tools
(HTTP → the repo's tools API) negotiates, and a Knowledge base answers
objections. Chatflows re-run the whole graph every user turn.

## 2. Stack up

```bash
make dify-up                 # clones dify @1.16.1 + boots ~10 containers
open http://localhost/install    # create the admin account
```

Then in the UI: Marketplace → install the **OpenAI model provider** plugin →
Settings → Model Provider → API key → set System Reasoning Model
**gpt-5.4-mini** (record the pasted value) and Embedding
`text-embedding-3-small`. Also install the **Dify Agent Strategies** plugin
(`langgenius/agent`) — the Agent node needs it.

Start the tools API on the host:

```bash
make dify-tools-api          # port 8078, backed by data/store.py
```

Linux only: add `extra_hosts: ["host.docker.internal:host-gateway"]` to the
api/worker services in `platforms/dify/upstream/docker/docker-compose.yaml`.

## 3. Fixtures & tools

- Tools: Tools → Custom → Create Custom Tool → paste
  `solutions/dify/tools_api/openapi.yaml` (server is
  `http://host.docker.internal:8078`, Auth None). Every tool call passes
  `conversation_ref = sys.conversation_id` — map that in each tool node.
- Knowledge: Knowledge → Create → upload `data/objections.md`; chunking
  General, delimiter `\n\n`, max 500, overlap 50; index High Quality;
  retrieval Hybrid, Top K 3, score 0.5. Wrap retrieval as a workflow →
  **Publish as Tool** named `objection_kb_search`. (KBs are NOT in the DSL
  export — note the re-import step.)

## 4. The chatflow, node by node

Conversation variables (Start node → Variables): `current_state` String
=`GREETING`, `verify_attempts` Number=0, `negotiation_turns` Number=0,
`outcome` String="", `human_followup` String=`no`.

1. **Question Classifier `intent_gate`** (every turn): classes
   `cease_contact` / `normal`. `cease_contact` → Variable Assigner
   (`outcome=cease_contact`, `current_state=CLOSING`) → Answer (scripted
   cease goodbye — copy the exact line from `shared/guards.py`
   SCRIPTED_GOODBYES).
2. **IF/ELSE `state_router`** on `current_state` — 4 branches.
3. **GREETING branch**: Question Classifier `greeting_intent`
   (`confirmed_identity` / `wrong_person_or_refusal` / `other`):
   - confirmed → Assigner `current_state=VERIFICATION` → **static Answer**
     asking for name+DOB+last4 (paste from the repo's ASK_VERIFICATION line);
   - wrong person → Assigner (`outcome=wrong_person`,
     `current_state=CLOSING`) → static Answer (scripted wrong-person goodbye
     — zero debt content, so nothing can leak);
   - other → LLM `greet` (system prompt = composed GREETING prompt; generate
     with `build_system_prompt('GREETING')`, record PROMPT_VERSION 1.0) → Answer.
4. **VERIFICATION branch**: **Parameter Extractor** `extract_id`
   (full_name, dob "YYYY-MM-DD", last4) → IF complete → **Tool
   `verify_identity`** (conversation_ref = `sys.conversation_id`) → IF
   `verified` → Assigner `current_state=NEGOTIATION` → Answer (verified
   line) ELSE Assigner `verify_attempts += 1` → IF `>= 3` → Assigner
   (`outcome=verification_failed`, `human_followup=yes`,
   `current_state=CLOSING`) → Answer (scripted lockout goodbye) ELSE Answer
   (mismatch line — never say which field failed).
5. **NEGOTIATION branch**: IF `negotiation_turns >= 6` → Assigner
   (`outcome=human_callback`, `current_state=CLOSING`) → Answer (scripted
   callback goodbye). ELSE Assigner `negotiation_turns += 1` → **Agent node
   `negotiator`** (Strategy Function Calling, Max Iterations 5; system
   prompt = composed NEGOTIATION prompt; tools: `get_account_summary`,
   `evaluate_offer`, `record_agreement`, `objection_kb_search`) → **LLM
   `outcome_extractor`** with Structured Output
   `{status: agreed|continue|callback|disputed, plan_type, amount,
   first_payment_date}` + Retry 3×/1000 ms + **Fail Branch → LLM
   `outcome_extractor_xl`** on `gpt-5.4` (the fallback showcase) → Variable
   Aggregator → IF on `status` → Assigner (`outcome=agreement` /
   `human_callback` / `human_followup` + `current_state=CLOSING` when
   terminal) → Answer (Agent output).
6. **CLOSING (ELSE)**: LLM `closer` (composed CLOSING prompt; summarize by
   `outcome`) → Assigner `current_state=DONE` → Answer.

Features: Content Moderation output keywords (`lawsuit, garnish, arrest,
destroy your credit, sue`) with a neutral preset reply; Conversation Opener =
the scripted opening line (from `shared/guards.py` OPENING_LINE_TEMPLATE with
"Alex Johnson"); Citations ON.

**Important for the shared logs:** keep the variable names `current_state`
and `outcome` exactly — the proxy reads them per turn via the variables API
and logs `state_transition`/`outcome` from them.

## 5. Publish + export

Publish → **Publish Update** (the API serves only published versions). Then
⋯ → **Export DSL** → save as `solutions/dify/riley-collections.yml`.
Re-import caveats: Secret-typed env vars and Knowledge bases are NOT in the
DSL — re-create per §3.

## 6. Wire the proxy

```bash
# .env: DIFY_API_BASE=http://localhost/v1
#       DIFY_API_KEY=app-...   (App → API Access)
make dify-backend            # port 8110 — real SSE streaming
make uat SOLUTION=dify
```

## 7. Notes

- The tools API tracks verification per conversation server-side — a
  prompt-injected agent still gets 401 on `get_account_summary`.
- Restarting the tools API resets verification/ledger state (in-memory).

## 8. Observability

**JSONL (the comparison source).** `session_start` now snapshots the
telemetry status + `kb_retrieval`; KB lookups surface as `tool_call` events
(the `objection_kb_search` node title from `node_finished` — retrieval runs
platform-side, no repo retrieval label); the proxy logs `telemetry_link`
with the Dify `conversation_id` on first discovery
(`solutions/dify/handler.py`) — that id matches a JSONL session to a Logs entry.

**In-product (primary surface).** Console at http://localhost → the app's
**Logs & Annotations** page (every conversation, per-node traces) and
**Monitoring** page (usage/latency charts). Nothing extra to configure.

**OTLP.** Platform-side: `fetch.sh` appends `platforms/dify/dify.env.example`
(`ENABLE_OTEL=true`, `OTLP_BASE_ENDPOINT=http://host.docker.internal:4318`)
to Dify's docker `.env` — verify both names against the fetched 1.16
`upstream/docker/.env.example`. The proxy emits no spans of its own;
`solutions/dify/app.py` only records the posture via `telemetry.set_status`.
Fail-silent: a missing collector drops spans, never a turn.

**Watching a run.** `make otel-up` before `make dify-up` → spans land in
`telemetry/spans.jsonl`. `COMPOSE_PROFILES=debug make otel-up` also starts
Jaeger at http://localhost:16686 — Dify's spans arrive under Dify's own
service names (not `riley-dify`); repoint `OTLP_BASE_ENDPOINT` at Jaeger
(`http://host.docker.internal:4319` from inside Dify's containers) only
for live eyeballing. Cloud trace sinks (Langfuse et al.) skipped — the
console is the dashboard.

**PII.** CE stores raw node I/O unredacted and spans may carry raw content —
local + synthetic sessions only; the masked JSONL is the only publishable
artifact. Quantitative comparison: the notebook's "Native observability"
section; qualitative: `docs/monitoring.md`.
