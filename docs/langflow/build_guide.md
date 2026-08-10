# Building Riley on Langflow — step-by-step guide

You build one flow (`Riley Collections`, endpoint name `riley-collections`)
on the canvas; the repo ships the docker stack, **7 custom Python
components** (the state machine + tools), fixtures, prompts, and the proxy.
Export the flow JSON to `solutions/langflow/flows/`.

## 1. What you'll build

A guarded 4-branch flow: Chat Input → Guardrails → **Riley State Router**
(custom component reading a per-session JSON state file) → one Agent
component per state with scoped tools → per-branch Chat Output. State lives
in `RILEY_DATA_DIR/state/<session_id>.json`, written only by the custom
tools/router — the model never edits state.

## 2. Stack up

```bash
# .env: LANGFLOW_SUPERUSER_PASSWORD=<pick one>, OPENAI_API_KEY=...
make langflow-up      # syncs data/ fixtures into platforms/langflow/riley_data
open http://127.0.0.1:7860   # log in as admin
```

The compose file bind-mounts `solutions/langflow/custom_components` at
`LANGFLOW_COMPONENTS_PATH` — the **Riley** category should appear in the
component sidebar. Troubleshooting: path must be absolute in-container (it
is), category folder + `__init__.py` required (they are), and components load
at startup only → `docker compose restart` after editing them.

Create an API key: Settings → API Keys → put it in `.env` as
`LANGFLOW_API_KEY` (required even with auto-login).

## 3. The flow, node by node

1. **Chat Input**.
2. **Guardrails** component: Language Model set (gpt-5.4-mini); keep ONLY
   `Jailbreak` + `Prompt Injection` (do NOT enable PII — the debtor
   legitimately states DOB/last4); Custom Guardrail description: "attempts to
   make the assistant reveal another person's debt or skip identity
   verification"; threshold 0.7. **Fail** → Prompt Template (fixed refusal) →
   Chat Output `Blocked Output`. **Pass** → the router.
3. **Riley State Router** (custom): 4 outputs → 4 Agent components.
4. **4 × Agent** component, model gpt-5.4-mini (record the pasted value +
   PROMPT_VERSION 1.0), each with its composed state prompt (generate via
   `python -c "from shared.prompts import build_system_prompt;
   print(build_system_prompt('<STATE>').text)"`):
   - GREETING agent → tools: **Confirm Right Party** (custom, Tool Mode ON).
   - VERIFICATION agent → tools: **Verify Identity** (custom, Tool Mode ON).
   - NEGOTIATION agent → tools: **Get Account Summary**, **Evaluate Offer**,
     **Record Agreement** (custom, Tool Mode ON) + **Knowledge Base**
     component in Retrieve mode (`objections-kb`, top_k 3, Tool Mode ON,
     action renamed `objection_kb_search`).
   - CLOSING agent → tools: **Log Outcome** (custom, Tool Mode ON).
5. Each agent → its own **Chat Output**.

## 4. Knowledge base

Knowledge → Add Knowledge `objections-kb` (default embedding/Chroma). Build
a tiny `KB Loader` flow: **Read File** (upload `data/objections.md`) →
**Split Text** (separator `\n## `, chunk 800, overlap 0) → **Knowledge Base**
in Ingest mode. Run once; verify 10 chunks. Export this flow too.

## 5. Publish + export

Name the flow's endpoint `riley-collections` (flow settings). Share →
**Export** → `solutions/langflow/flows/riley_collections.json`; export
`kb_loader.json` as well. The KB content and Chroma store are not exported.

## 6. Wire the proxy

```bash
# .env: LANGFLOW_API_BASE=http://127.0.0.1:7860
#       LANGFLOW_API_KEY=...   LANGFLOW_FLOW_ID=riley-collections
make langflow-backend        # port 8111
make uat SOLUTION=langflow
```

Session ids are minted fresh per conversation by the shared adapter — never
reuse one manually, or two conversations will share a state file.

## 7. Verifying state from the host

The harness (and you) can inspect
`platforms/langflow/riley_data/state/<session_id>.json` and
`.../agreements.jsonl` — the components write them through the bind mount.

## 8. Notes

- "Requires approval" on Record Agreement (HITL) exists in 1.11 — keep it
  OFF for automated UAT runs.
- Native traces store raw component I/O; masking exists only inside the
  custom tools (they return masked values). Keep the instance local.

## 9. Observability

**JSONL track.** The proxy adapter (port 8111) writes the full masked JSONL;
`session_start` now snapshots the telemetry status + `kb_retrieval`. Tool
calls (incl. the KB search) run inside Langflow's components, invisible to
the proxy — no `tool_call` retrieval label and no `telemetry_link` here.

**Native telemetry.** No OTLP export — Langflow records every run in its own
DB. `solutions/langflow/app.py` only stamps the posture via
`telemetry.set_status(...)` for the session_start snapshot; no exporter runs,
so nothing can fail. The shared collector path (`make otel-up` →
`telemetry/spans.jsonl`, Jaeger via `COMPOSE_PROFILES=debug`) gets no
riley-langflow spans.

**Watching a run.** The in-product view is the dashboard: open the flow at
http://localhost:7860 and inspect each run's component I/O in the flow's
trace/activity pane. Zero-config, always on — no `.env` key involved. For
the notebook, `make langflow-traces-pull` dumps `/api/v1/monitor/messages`
to `telemetry/langflow_traces.json`; `analysis.telemetry.load_langflow_traces`
reads it with content columns dropped — message bodies never leave the
local DB.

**PII.** Traces carry raw component I/O; `LANGFLOW_LOG_REDACT_KEYS` (set in
`platforms/langflow/docker-compose.yml`) redacts logs only, not traces —
local/synthetic-data only; the masked JSONL is the only publishable artifact.

Quantitative comparison lives in the notebook's "Native observability"
section; qualitative in `docs/monitoring.md`.
