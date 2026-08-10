# Building Riley on n8n — step-by-step guide

You build the workflows in the n8n canvas; the repo supplies the stack, the
fixtures, the prompts, and the proxy. Export every workflow JSON back to
`solutions/n8n/workflows/` after meaningful changes.

## 1. What you'll build

Ten workflows around a Data-Table-backed state machine: a chat entry
(`riley_chat`), a core router (`riley_core`) with 4 AI Agent nodes (one per
state), 5 tool sub-workflows, a KB ingest flow, an error workflow, and a seed
workflow. n8n has no FSM primitive — the pattern is **Data Table `sessions` +
Switch on `state` + a Code-node transition gate** (LLM proposes, code
disposes).

## 2. Stack up

```bash
# .env: set N8N_ENCRYPTION_KEY (any long random string — losing it orphans credentials)
make n8n-up          # http://localhost:5678 → create the owner account
```

Create Data Tables (left sidebar → Data Tables): `debtors`, `sessions`,
`events`, `agreements`. Columns follow the seed/tool steps below (n8n infers
them on first insert).

## 3. Seed the fixtures

```bash
.venv/bin/python -m solutions.n8n.generate_seed_workflow
```

New workflow `seed_fixtures`: **Manual Trigger → Code** (paste
`solutions/n8n/seed_fixtures.code.js`) **→ Data Table: Insert** into
`debtors`. Run once. (2.x Code nodes cannot read env/files — that's why the
generator embeds the fixtures; re-run + re-paste after any `data/` change.)

Same pattern for `kb_ingest`: **Manual Trigger → Code** (paste
`kb_items.code.js`) **→ Simple Vector Store: Insert Documents** (Default Data
Loader ← Recursive Character Text Splitter, chunk 400/overlap 40 ←
Embeddings OpenAI `text-embedding-3-small`). Note: the Simple Vector Store is
in-memory — re-run `kb_ingest` after every n8n restart.

## 4. Tool sub-workflows (5)

Each: **Execute Sub-workflow Trigger** with a typed Workflow Input Schema →
logic → return. `session_id` must be a **fixed expression from the caller,
never model-filled** (anti-spoofing).

1. `wf_verify_identity(session_id, full_name, dob, account_last4)` — Get
   `sessions` row → Get `debtors` row (D-001) → Code: exact compare
   (case-insensitive name, exact dob YYYY-MM-DD, exact last4), increment
   `verify_attempts` on mismatch, set `verified`/`state` on success, at 3
   failures set `state=CLOSING`, `outcome=verification_failed`,
   `human_followup=true` → Update `sessions` → return only
   `{verified, attempts_left}` (never the stored values).
2. `wf_get_account_summary(session_id)` — IF `verified==true` → return
   `{account_masked: "***4821", creditor, balance, days_overdue}` ELSE
   `{error: "identity_not_verified"}`.
3. `wf_evaluate_offer(plan_type, amount?, months?, deferral_days?)` — one
   pure **Code** node transcribing the canonical constants
   (discount 0.10; plans 3→$800 / 6→$400; deferral ≤30 days, only
   `days_overdue<120`, once per session). This is the ONLY place the rules
   live in n8n — keep it in sync with `data/rules.py`.
4. `wf_record_agreement(session_id, plan_type, amount, months?, first_payment_date)` —
   re-run the rules check, Insert into `agreements`, Update `sessions`
   (`state=CLOSING`, `outcome=agreement`).
5. `wf_log_event(session_id, event, payload)` — Code `maskPII`
   (`(\d{4})-\d{2}-\d{2} → $1-**-**`, `\b\d{3,}(\d{4})\b → ***$1`) → Insert
   into `events`. Not exposed to agents; called by `riley_core`.

## 5. `riley_core` — the state machine

**Execute Sub-workflow Trigger** `(session_id, message)` →

1. **Data Table: Get** `sessions` (create row `state=GREETING`,
   `debtor_id=D-001` if missing).
2. **Switch `Route by State`** on `{{ $json.state }}` → 4 outputs.
3. **4 × AI Agent** node (one per state):
   - System Message: paste the composed prompt for that state. Generate it
     with `python -c "from shared.prompts import build_system_prompt;
     print(build_system_prompt('GREETING').text)"` (repeat per state) and
     record **PROMPT_VERSION 1.0** here: ☐ pasted `____`
   - Model: OpenAI Chat Model, **gpt-5.4-mini** (the shared default —
     record the pasted value), Retry On Fail 3×/1500 ms, **Enable Fallback
     Model** → second OpenAI Chat Model `gpt-5.4`.
   - Memory: Simple Memory, Session ID `{{ $json.session_id }}`, window 12.
   - Require Specific Output Format ON → **Structured Output Parser** schema:
     `{"reply": "...", "next_state": "GREETING|VERIFICATION|NEGOTIATION|CLOSING",
     "flags": []}` (flag enum: `human_followup, disputed, cease_contact,
     callback_requested, agreement_reached, wrong_person`).
   - Tools (Call n8n Workflow Tool sub-nodes): GREETING none; VERIFICATION
     `wf_verify_identity`; NEGOTIATION `wf_get_account_summary`,
     `wf_evaluate_offer`, `wf_record_agreement` + the **Simple Vector Store**
     in *Retrieve Documents (As Tool)* mode named `objection_kb_search`
     (Limit 3); CLOSING none.
4. **Code `Apply Transition Rules`** — the deterministic gate. Legality map:
   `GREETING→[VERIFICATION,CLOSING,GREETING]`,
   `VERIFICATION→[NEGOTIATION,CLOSING,VERIFICATION]`,
   `NEGOTIATION→[CLOSING,NEGOTIATION]`, `CLOSING→[CLOSING]`; hard gates:
   `!verified` blocks VERIFICATION→NEGOTIATION, `verify_attempts>=3` and
   `negotiation_turns>=6` force CLOSING (set `outcome` accordingly);
   increment `negotiation_turns` in NEGOTIATION; derive `outcome` from flags.
   Also run a `disclosure_check` when `verified==false`: regex
   `2,?400|balance|Aurora Retail Card|\$` on the reply → replace with the
   safe re-ask line + call `wf_log_event('guardrail', …)`.
5. **Data Table: Update** `sessions` → **Set** node returning
   `{output: reply, state, outcome}` ← this envelope is what the repo proxy
   logs — don't rename the keys.

## 6. `riley_chat` — the entry

**Chat Trigger** (Hosted Chat, Authentication **Basic Auth** — put the same
credentials into `.env` as `N8N_CHAT_AUTH_USER/PASSWORD`; Response Mode
**When Last Node Finishes**, streaming OFF) → Execute Sub-workflow
`riley_core` (`session_id={{ $json.sessionId }}`,
`message={{ $json.chatInput }}`) → respond with `riley_core`'s output.

Optional: Error Trigger workflow `riley_errors` + Settings → Error Workflow
on every workflow.

## 7. Publish + export (⚠ the classic gotcha)

**Publish** every workflow — the chat webhook serves the *published* version;
Save alone does nothing for the API. Then Editor → ⋯ → **Download** each
workflow JSON into `solutions/n8n/workflows/` (10 files). Data Tables aren't
exported — the seed workflow covers them.

## 8. Wire the proxy

```bash
# .env: N8N_CHAT_WEBHOOK_URL=<the Chat Trigger's webhook URL>
#       N8N_CHAT_AUTH_USER / N8N_CHAT_AUTH_PASSWORD
make n8n-backend        # port 8109
curl -s localhost:8109/health
```

Open WebUI → `riley-n8n`. Then `make uat SOLUTION=n8n`.

## 9. Deviations to record in deviations.md

Pre-seeded in this folder — update if your build differs.

## 10. Observability

**JSONL track.** Unchanged source of truth: the proxy on 8109 writes it;
`session_start` now snapshots telemetry status (`telemetry.set_status` in
`solutions/n8n/app.py`) plus `kb_retrieval`. The proxy is a dumb pipe, so it
logs only `state_transition`/`outcome` from the workflow envelope — model and
tool events (including the `tool_call` retrieval label) stay in n8n's own
execution data, and no `telemetry_link` is emitted (the webhook response
carries no trace id).

**Native telemetry.** n8n 2.x OTel, wired in `platforms/n8n/docker-compose.yml`
(`N8N_OTEL_ENABLED=true`, `N8N_OTEL_EXPORTER_OTLP_ENDPOINT=
http://host.docker.internal:4318` — verify the exact env names against the
fetched 2.28.5 image). Fail-silent: a missing collector never affects a run.
Spans carry workflow metadata but no session ids (`docs/monitoring.md`).

**Watching a run.** `make otel-up` before `make n8n-up` (the container, not
the proxy, is the span source); spans land in `telemetry/spans.jsonl`.
`COMPOSE_PROFILES=debug make otel-up` also starts Jaeger at
http://localhost:16686 — the default pipeline is file-only, so for live
eyeballing repoint `N8N_OTEL_EXPORTER_OTLP_ENDPOINT` at Jaeger's OTLP ingest
(`http://host.docker.internal:4319` from inside the n8n container).

**Dashboard.** The built-in Executions list is the primary surface:
http://localhost:5678 → Executions, per-node input/output for every run.
Execution-data retention/redaction is an admin setting; Insights is a paid
tier. No cloud key involved.

**PII.** Execution data and spans hold raw messages — keep them local,
screenshot only synthetic sessions; the masked JSONL is the only publishable
artifact. Quantitative comparison lives in the notebook's "Native
observability" section; qualitative in `docs/monitoring.md`.
