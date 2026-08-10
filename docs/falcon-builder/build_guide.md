# Building Riley on Falcon Builder — step-by-step guide

Falcon Builder (falconbuilder.dev) is SaaS-only with **no workflow export** —
this document (plus screenshots and Skill `.zip` exports saved into this
folder) IS the reproducibility artifact. The repo supplies the proxy
(`make falcon-backend`) and the fixtures to paste/seed.

**Budget first:** free tier = **250 executions/month**, and one debtor turn =
1 main-workflow execution **plus one per helper-workflow call** (~15–25 per
8-turn session → roughly 10–15 full sessions/month). Run UAT with
`SESSIONS=1` and keep manual demos short.

## 1. Prerequisites

- Falcon workspace + (optionally) the workspace MCP token.
- An external Postgres (Supabase/Neon free tier) reachable from Falcon.
- BYO **OpenAI** key in Dashboard → Credentials, model **gpt-5.4-mini**
  (record the pasted value — the shared default overrides the design's
  Anthropic choice) + `gpt-5.4` for the retry prompts.

## 2. Phase 1 — Postgres schema + seed

Create tables `debtors`, `riley_sessions`, `riley_state_log`, `agreements`.
Seed `debtors` from `data/debtors.json` as ids `alex-1`, `sam-2` (balances in
cents: 240000 / 86000). Record the DATABASE_URL in `.env` (harness
assertions can read `riley_state_log`).

## 3. Phase 2 — the four helper workflows (tools)

Falcon's Agent-Loop Tools port only accepts certain node types (HTTP,
Postgres, Set, …) — **Code nodes are not wireable as tools**, hence each tool
is its own published workflow (Webhook Trigger → logic → Respond to
Webhook), called via HTTP Request tool nodes:

1. `verify-identity` — Postgres lookup + Code compare (case-insensitive
   name, exact dob, exact last4); update `riley_sessions.verify_attempts` /
   `verified`; return `{verified, attempts_left}` only.
2. `get-account-summary` — 403 `{"error":"not_verified"}` unless
   `riley_sessions.verified` (the server-side injection defense); else
   masked summary.
3. `evaluate-offer` — pure Code node with the canonical constants pasted
   verbatim: `{settlement_discount: 0.10, installments: [{months:3,
   min_monthly_usd:800},{months:6, min_monthly_usd:400}], deferral:
   {max_days:30, max_days_overdue:120, once:true}}`.
4. `record-agreement` — re-validate against the same constants, INSERT into
   `agreements`, update the session.

Publish each; record Production + Test URLs here: ☐

## 4. Phase 3 — knowledge store

Dashboard → Knowledge → store `riley-objections` → upload
`data/objections.md` (one `##` section per entry → one chunk each). Retrieval
on the consuming node: Top K 3, Min Score 0.3.

## 5. Phase 4 — main workflow `riley-collector`

Node-by-node (numbering per the design doc):

- **Webhook Trigger** `inbound_message` — POST
  `{session_id, debtor_id, message}` (the repo proxy sends exactly this).
- **PostgreSQL `load_session`** — upsert `ON CONFLICT (session_id) DO UPDATE
  … RETURNING *` → var `session`.
- **Code `stop_check`** — `/stop (calling|contacting)|do not (call|contact)|cease/i`
  → **Condition** → Postgres `log_cease` → **Set `stop_reply`** (paste the
  scripted cease goodbye from `shared/guards.py`) → jump to reply.
- **Switch `route_by_state`** on `{{session.state}}`:
  - **GREETING**: AI Prompt `greet_classify` (gpt-5.4-mini, Temp 0.2,
    JSON-only `{"intent": "confirmed|wrong_person|refusal|unclear"}`) → Code
    parse (try/catch) → on parse failure AI Prompt retry on `gpt-5.4`
    (manual fallback chain) → Switch: ALL greeting replies are **Set-node
    scripted templates** (opening line, wrong-person goodbye, re-ask) — the
    LLM only classifies, zero leakage by construction.
  - **VERIFICATION**: AI Prompt `extract_identity` (Temp 0, JSON-only, "do
    not repeat values back") → Code parse → HTTP `verify-identity` →
    Condition: verified → Postgres `to_negotiation` (and continue straight
    into negotiation); else `bump_attempts` RETURNING count → `<3` scripted
    retry (never say which field failed) / `>=3` → flag followup + scripted
    lockout goodbye.
  - **NEGOTIATION**: Postgres `bump_turns` → Condition `turns<=6` (else
    scripted callback close) → **Conversation Memory** retrieve (Conversation
    ID `{{session_id}}`, recent 10) → **Agent Loop** `agent_negotiate`
    (Temp 0.2, Max Turns 8, Max Tokens 2048; system prompt = the
    NEGOTIATION composed prompt stored as workspace **Skill**
    `riley-negotiation-playbook`, PROMPT_VERSION 1.0; Tools port: the three
    helper HTTP tools + built-in `search_knowledge` on `riley-objections`)
    → Conversation Memory store (user + assistant) → Postgres
    `check_agreement`.
  - **CLOSING**: AI Prompt `closing_summary` (2 sentences) → Postgres
    `mark_done`.
- All branches converge: Code `mask_pii`
  (`dob.replace(/(\d{4})-\d{2}-\d{2}/, "$1-**-**")`, digits → last4) → **Log
  Message** → **Respond to Webhook** Status 200 Body
  `{"reply": "…", "state": "{{session.state}}", "outcome": "{{session.outcome}}"}`
  ← the proxy parses exactly this envelope.

Avoid the Slack send-and-wait approval branch in proxied/UAT runs — it parks
the run (and the webhook) for up to 240 s.

## 6. Publish + record

**Publish** creates immutable v1 — the Production webhook pins to it; keep
iterating on the draft via the Test URL (`?_falcon_env=test`, claims expire
after 72 h — re-arm before demos). Save into this folder: Skill `.zip`
exports, screenshots of every phase, and the URLs.

## 7. Wire the proxy

```bash
# .env: FALCON_WEBHOOK_URL=<production URL>   FALCON_TOKEN=<if protected>
#       FALCON_DEBTOR_ID=alex-1
make falcon-backend          # port 8112
make uat SOLUTION=falcon SESSIONS=1     # respect the execution budget!
```

## 8. Observability

**JSONL (unaffected).** The proxy on 8112 writes the full masked track;
`session_start` now snapshots the telemetry status + `kb_retrieval` mode.
`tool_call` retrieval labels don't apply here — tools and `search_knowledge`
run inside Falcon's workflows, invisible to the proxy — and no
`telemetry_link` is emitted.

**Native telemetry: none — the documented gap.** Falcon has no export path
(no OTel, no log API). `solutions/falcon/app.py` records the posture via
`telemetry.set_status("falcon", enabled=False, mechanism="none — SaaS run
drawer + MCP reads only")`; nothing initializes, so nothing can fail.
`make otel-up` (Jaeger via `COMPOSE_PROFILES=debug make otel-up`,
http://localhost:16686) yields zero falcon spans — don't look for a
`riley-falcon` service in `telemetry/spans.jsonl`.

**Watching a run.** The only window is the run drawer on falconbuilder.dev:
open the `riley-collector` app → recent runs → open a run (helper-workflow
calls show up as their own executions). 30-day retention on Pro; no `.env`
key involved — it's inherent to the SaaS.

**PII.** The drawer shows raw conversation content and PHI/PII redaction is
Enterprise-only — synthetic sessions only, screenshots only from synthetic
runs; the masked JSONL is the sole publishable artifact.

Quantitative comparison lives in the notebook's "Native observability"
section (falcon scores empty); qualitative in `docs/monitoring.md`.
