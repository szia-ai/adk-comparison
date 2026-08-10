# Native monitoring & observability — the 13th comparison dimension

Every platform in this comparison ships some story for "watch what your agent
did". This document compares those stories; the quantitative side (span
volume, token attributes, correlation coverage) lives in the notebook's
*Native observability* section.

## How we measured (dual-track)

- **Core metrics** (TTFT, tokens, gate violations, judge scores) come from the
  shared masked JSONL only — every solution logs it identically, so those
  tables stay apples-to-apples.
- **Native telemetry** runs ON by default (`TELEMETRY_ENABLED=true`): each
  solution initializes its own mechanism and exports to a local
  otel-collector (`make otel-up`) that writes `telemetry/spans.jsonl`
  (gitignored). Flagship cloud sinks additionally activate when their keys
  exist in `.env`.
- **PII stance:** native spans may carry raw prompts/completions. They never
  leave this machine; the masked JSONL is the only publishable artifact, and
  screenshots of any dashboard must come from synthetic sessions only.

## Summary table

| solution | native mechanism | setup effort | OTLP/OSS export | flagship dashboard | content capture control | gaps |
|---|---|---|---|---|---|---|
| pydantic-ai | Logfire SDK (OTel-based) | 1 call + instrument | yes (span processors) | Logfire cloud (token-gated) | scrubbing defaults, `ScrubbingOptions` | cloud account for the UI |
| langgraph | LangSmith | env vars | OTel side-channel (`LANGSMITH_OTEL_ENABLED`) | LangSmith cloud (key-gated) | anonymizer hooks / hide-io env | OTel path is coupled to the key; without it: sparse |
| strands | StrandsTelemetry (pure OTel) | 1 call | yes, native | none (bring your own UI) | no built-in redaction — DIY exporters | no vendor dashboard |
| openai-agents | SDK trace processors | zero-config | via our bridge processor (`riley.bridge=true`) | OpenAI Traces dashboard (on by default) | `trace_include_sensitive_data` | dashboard is cloud + closed; bridge is an approximation |
| google-adk | OTel env-native | env + 1 call | yes, native | Cloud Trace / adk web (out of scope) | span-content flags off by default | token attrs use Gemini field names |
| crewai | app.crewai.com tracing | account + login | none — our event-bus bridge only | AMP dashboard (behind login; off here) | Enterprise-only redaction | no OTLP; flagship behind account wall |
| agent-framework | built-in observability | env + 1 call | yes, native (gen_ai semconv) | DevUI / Azure Monitor (out of scope) | `ENABLE_SENSITIVE_DATA` (off here) | Azure-centric dashboards |
| haystack | Tracer protocol | custom adapter (we wrote one) | via our `RileyOtelTracer` | Langfuse integration (skipped) | `HAYSTACK_CONTENT_TRACING_ENABLED` (off here) | 3.0 ships no OTel tracer |
| n8n | native OTel (2.x env) + execution log | compose env | yes, native | built-in executions UI + Insights (paid) | 2.x execution-data redaction (admin) | spans carry workflow metadata, no session ids |
| dify | built-in logs UI + APM integrations | env (`ENABLE_OTEL` — verify at 1.16) | claimed ≥1.3 (verify) | in-product Logs/Monitoring; Langfuse (skipped) | none on CE (raw node I/O stored) | trace redaction missing on CE |
| langflow | DB-backed traces + monitor API | zero-config (always on) | none — `make langflow-traces-pull` dumps to a file | in-product Flow Activity / trace view | `LANGFLOW_LOG_REDACT_KEYS` (logs only, not traces) | no OTLP; raw messages in local DB |
| falcon | run drawer + Skills/MCP reads | n/a | **none** | falconbuilder.dev run drawer (30-day on Pro) | PHI/PII redaction Enterprise-only | the documented gap: no export at all |

## Running the dashboards

Everything below assumes the local collector is up first:

```bash
make otel-up                          # collector only → telemetry/spans.jsonl
COMPOSE_PROFILES=debug make otel-up   # + Jaeger UI on http://localhost:16686
```

**Jaeger (local, works for every OTLP-exporting solution).** The default
pipeline writes spans to the file only — Jaeger is an optional sidecar and
starts empty. To eyeball a run live, start the backend with its exporter
pointed at Jaeger's OTLP ingest instead of the collector:

```bash
OTEL_EXPORTER_OTLP_ENDPOINT=http://localhost:4319 make <slug>-backend
```

then pick the `riley-<slug>` service at http://localhost:16686. That run's
spans skip the collector file (it's either/or per process — the collector on
:4318 remains the default so the notebook dataset keeps filling). Works for
all eight coded solutions plus n8n; crewai/openai-agents/haystack spans carry
`riley.bridge=true`.

**Logfire — pydantic-ai.** Create a free project at logfire.pydantic.dev,
put its write token in `.env` as `LOGFIRE_TOKEN`, restart the backend. The
project's Live view shows agent runs with pydantic-ai instrumentation;
Logfire's scrubbing defaults apply to content. Without the token nothing is
sent (`send_to_logfire="if-token-present"`); the local OTLP path runs either
way.

**LangSmith — langgraph.** Set `LANGSMITH_API_KEY` in `.env`, restart the
backend; runs appear under the `riley-langgraph` project on
smith.langchain.com as per-turn run trees. Note the asymmetry: without the key, langgraph's local
span output is sparse (the OTel side-channel is coupled to LangSmith
tracing) — the availability matrix records this honestly.

**OpenAI Traces — openai-agents.** No extra key: the Agents SDK exports to
the OpenAI dashboard by default over `OPENAI_API_KEY`. Open
platform.openai.com → Dashboard → Traces; traces group by our session ids
(`RunConfig.group_id`), so the session id itself is the cross-reference key
between a dashboard trace group and its JSONL session.

**In-product UIs — the visual platforms.** n8n: http://localhost:5678 →
Executions (per-node I/O for every run). Dify: the app's Logs and Monitoring
pages in the console at http://localhost. Langflow: the flow's trace/activity
pane at http://localhost:7860, plus `make langflow-traces-pull` to dump the
message log for the notebook. Falcon: the run drawer on falconbuilder.dev —
the one platform with no export path.

**PII reminder.** All of these views can show raw conversation content.
Fixtures are synthetic, but the policy stands: dashboards stay local/private,
and any screenshot published (blog, README) must come from a synthetic
session — the masked JSONL remains the only publishable artifact.

## Per-solution notes

**pydantic-ai / Logfire.** The most polished story here: one `configure` call,
first-class pydantic-ai instrumentation, scrubbing on by default, SQL over
spans in the cloud UI. Our setup dual-sinks: Logfire cloud when
`LOGFIRE_TOKEN` exists, local OTLP always.

**langgraph / LangSmith.** Cloud-first: run trees, evals tie-in, per-project
dashboards. The OTel side-channel gives local spans, but only alongside the
cloud key — without `LANGSMITH_API_KEY` the local track sees little (an
honest asymmetry, recorded in the availability matrix).

**strands.** The purist: pure OTel + gen_ai semantic conventions, no vendor
lock, no dashboard. `trace_attributes` made session correlation trivial.

**openai-agents.** Zero-config dashboard on platform.openai.com — traces
group by our session ids via `RunConfig.group_id`. Local visibility needs the
bridge processor we wrote; bridged spans are labeled so the matrix doesn't
credit the SDK with native OTLP.

**google-adk.** OTel-native via env; spans carry `gen_ai.*` with
Gemini-flavored usage fields even when LiteLLM serves OpenAI models.

**crewai.** The flagship (app.crewai.com) sits behind an account and stays
off here. Locally, observability is DIY: our event-bus bridge emits
LLM/tool spans without message bodies.

**agent-framework.** Clean gen_ai-semconv OTel with an explicit sensitive-data
switch — the most privacy-conscious default of the eight SDKs.

**haystack.** A well-designed Tracer protocol, but 3.0 ships no OTel
implementation — our 40-line adapter fills the hole. Content capture is a
single env flag, off here.

**n8n / dify / langflow / falcon.** The platforms show the full spectrum:
n8n exports OTel and keeps a rich execution log; dify's CE stores raw node
I/O with no redaction (its OTel env is version-dependent — verify on the
fetched stack); langflow records everything in its own DB with a pull API but
no push export; falcon exports nothing — its run drawer is the only window,
and that's the headline finding of this dimension.

## Blog takeaways

The spectrum runs from **built-in-cloud** (Logfire, LangSmith, OpenAI traces
— excellent UX, account required, content leaves your machine), through
**OTel-native** (strands, ADK, MAF, n8n — composable, bring your own UI),
to **DIY** (crewai events, haystack protocol, langflow pull) and **none**
(falcon). For a regulated domain like collections, the deciding questions are
redaction controls and export ownership — and they split the field cleanly.
