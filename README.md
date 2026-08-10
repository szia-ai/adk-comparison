# adk-comparison

Comparing 12 agentic app builder platforms by building the **same** application with each:
"Riley", an outbound debt-collection assistant with hard state gating
(GREETING → VERIFICATION → NEGOTIATION → CLOSING), fixed negotiation rules, and strict
guardrails. Business rules, prompts, mock data, logging, and evaluation are shared and
identical everywhere — only the agentic engine differs. See `CLAUDE.md` for the rules of
the game and `design/` for the per-platform design docs.

## Environment

- **Python 3.13** — crewai pins `<3.14`; everything else supports 3.13. One root venv for
  all 8 coded frameworks (no per-solution venvs).
- Exact `==` pins in `pyproject.toml` are the reproducibility mechanism (no lockfile).
  **Pin date: 2026-08-09/10.**
- All 8 frameworks resolve together — nothing is excluded from the `all` extra. Three
  adjustments were needed:
  - `websockets==15.0.1` — intersection of openai-agents (`>=15,<17`) and google-adk (`>=15.0.1,<16`).
  - `aiosqlite==0.21.0` — crewai caps `<0.22`.
  - MS Agent Framework via `agent-framework-core` + `agent-framework-openai` — the
    `agent-framework` metapackage caps `fastapi<0.140` (via its ag-ui component) and pulls
    pre-release Azure packages.

## Setup

```bash
make setup                 # uv venv (3.13) + install .[all,dev] + pre-commit + seed the store
cp .env.example .env       # then fill in OPENAI_API_KEY (required) and anything optional
```

Every key in `.env.example` is commented. `OPENAI_API_KEY` is the only hard requirement
for text mode; platform proxies validate their own keys at startup.

Optional but recommended before comparison runs: `make otel-up` (local telemetry
collector — backends run fine without it) and `make build-kb` after any edit to
`data/objections.md` (regenerates the committed embedding cache).

## Running a solution

Every solution serves OpenAI-compatible `POST /v1/chat/completions` (SSE streaming) on a
fixed port; voice targets (phases 4–5) use the same port + 100.

| slug | port | runtime | start |
|---|---|---|---|
| pydantic-ai | 8101 | embedded | `make pydantic-ai-backend` |
| langgraph | 8102 | embedded | `make langgraph-backend` |
| strands | 8103 | embedded | `make strands-backend` |
| openai-agents | 8104 | embedded | `make openai-agents-backend` |
| google-adk | 8105 | embedded | `make google-adk-backend` |
| crewai | 8106 | embedded | `make crewai-backend` |
| agent-framework | 8107 | embedded | `make agent-framework-backend` |
| haystack | 8108 | embedded | `make haystack-backend` |
| n8n | 8109 | proxied | `make n8n-up` + build flow (see `docs/n8n/`) + `make n8n-backend` |
| dify | 8110 | proxied | `make dify-up` + build app (see `docs/dify/`) + `make dify-backend` |
| langflow | 8111 | proxied | `make langflow-up` + build flow (see `docs/langflow/`) + `make langflow-backend` |
| falcon | 8112 | proxied | SaaS build (see `docs/falcon-builder/`) + `make falcon-backend` |

Always start backends from the repo root (module paths are `solutions.<slug>.app`; some
solution folders share names with their pip packages, which is harmless as subpackages
but do not put `solutions/` itself on `sys.path`).

`GET /health` on any backend reports its solution, runtime, model, and prompt version.

## Frontends

- **Chat:** Open WebUI with all 12 endpoints pre-configured — `make frontend-chat`, then
  open http://localhost:3000 and pick a `riley-<slug>` model. (Phase 2+)
- **Voice:** minimal static page (mic → WebSocket → playback with barge-in) —
  `make frontend-voice`, then open http://localhost:8090 and pick a solution. (Phase 4+)

## UAT

```bash
make uat SOLUTION=pydantic-ai              # 3 personas via the uniform endpoint
make uat SOLUTION=falcon SESSIONS=1        # respect Falcon's 250 executions/month
```

The harness resets the shared store, drives 3 debtor personas (cooperative payer /
wrong person / hostile-broke) with an LLM simulator on `JUDGE_MODEL`, and asserts the
shared compliance rules: no pre-verification disclosure, the 3-attempt verification gate,
offer math, no threats, correct terminal outcome, PII masked in logs. The backend must
already be running.

## Analysis

`make analyze` executes `analysis/compare.ipynb` (or open it interactively). It reads
only `logs/*/*.jsonl` and renders: TTFT / turn-time stats (annotated embedded vs proxied;
degenerate TTFTs from non-streaming platforms reported separately), token/cost/tool/error
stats, state-coverage and gate-violation tables, and `JUDGE_MODEL`-scored quality on
masked transcripts (one fixed rubric for every solution; cached in
`analysis/.judge_cache.json`). Filters (datetime / model / mode / run-type / solution)
are at the top of the notebook. A final "Native observability" section reads
`telemetry/` (collector span exports + the langflow dump from
`make langflow-traces-pull`) and renders the observability availability matrix,
spans-per-turn, and JSONL-vs-span latency cross-checks.

## Objection KB retrieval modes

`KB_RETRIEVAL=vector` (default) makes every solution retrieve objections with
embeddings: framework-native engines where they exist (pydantic-ai `Embedder`,
langchain `InMemoryVectorStore`, haystack embedding retriever, crewai
`Knowledge`/Chroma, openai-agents hosted `FileSearchTool` via `RILEY_VS_ID`),
and a shared engine (`data/kb.py`, cosine over the committed embedding cache)
for strands / google-adk / agent-framework. `KB_RETRIEVAL=keyword` reverts to
the deterministic shared keyword search (also the automatic fallback without
an API key or cache). Regenerate the cache after editing `data/objections.md`:
`make build-kb`; provision the hosted store once with
`python scripts/build_kb.py hosted`. Every `objection_kb_search` log line
carries a `retrieval` label the notebook aggregates.

## Logs & privacy (dual-track)

**Shared JSONL** (`shared/logging.py`):
`ts, solution, runtime, run_id, session_id, turn_id, mode, run_type, model, event, payload`.
PII is masked unconditionally at the logger (DOB → `1985-**-**`, account → `***4821`) —
this repo is public. `logs/` is gitignored. Every core comparison table reads only these
logs.

**Native telemetry** is itself a comparison dimension and runs ON by default
(`TELEMETRY_ENABLED=true`): each platform's own mechanism exports to a local
otel-collector — `make otel-up`, spans land in `telemetry/spans.jsonl` (gitignored).
Flagship cloud dashboards (Logfire, LangSmith, OpenAI traces) activate automatically when
their keys exist in `.env`. Native spans may carry raw prompts — they stay local; the
masked JSONL is the only publishable artifact. Qualitative comparison of the 12
monitoring stories: [docs/monitoring.md](docs/monitoring.md).

**Watching a run on a dashboard** (setup details per solution in
`docs/<slug>/practice.md` / `build_guide.md`, how-to in
[docs/monitoring.md](docs/monitoring.md)):

| where | solutions | activation |
|---|---|---|
| Jaeger (local) | all OTLP exporters (8 coded + n8n) | `COMPOSE_PROFILES=debug make otel-up`, run the backend with `OTEL_EXPORTER_OTLP_ENDPOINT=http://localhost:4319` → http://localhost:16686 |
| Logfire cloud | pydantic-ai | `LOGFIRE_TOKEN` in `.env` |
| LangSmith cloud | langgraph | `LANGSMITH_API_KEY` in `.env` (also unlocks its local OTel side-channel) |
| OpenAI Traces | openai-agents | automatic with `OPENAI_API_KEY` — platform.openai.com → Traces |
| in-product UIs | n8n · dify · langflow · falcon | Executions list · app Logs/Monitoring · flow trace pane · SaaS run drawer |

## Repo layout

```
design/           per-solution design docs (input only — do not modify)
prompts/          canonical prompt base, PROMPT_VERSION-headed, used by ALL solutions
data/             shared fixtures + rules + SQLite store all tools query
shared/           framework-free: config, JSONL logger, prompt loader, adapter base
solutions/<slug>/ one folder per solution (code + exported artifacts)
platforms/<slug>/ docker-compose stacks for n8n / dify / langflow / otel collector
frontends/        chat (Open WebUI) + voice (static page)
tests/            shared UAT harness + unit tests
analysis/         compare.ipynb + importable helper modules
telemetry/        native span exports (gitignored, local only)
docs/<slug>/      how each solution works: theory, practice, deviations
docs/monitoring.md  the observability comparison write-up
```


## Voice matrix

| slug | voice port | mechanism | speech/realtime models (logged per session) |
|---|---|---|---|
| openai-agents | 8204 | native RealtimeAgent | gpt-realtime-2.1, gpt-4o-mini-transcribe, voice ash |
| google-adk | 8205 | native Gemini Live (run_live) — the allowed model exception | gemini-2.5-flash-native-audio-preview-12-2025 (needs GOOGLE_API_KEY) |
| strands | 8203 | native experimental BidiAgent | OpenAI Realtime bidi (gpt-realtime) |
| all others | chat port + 100 | shared STT→agent→TTS bridge (`make <slug>-backend-voice`; chat backend must be running) | gpt-4o-mini-transcribe + gpt-4o-mini-tts |

Wrapper-voice TTFT is a separate latency class (serial STT→chat→TTS) — the
analyzer annotates it. Falcon's voice target exists but mind the 250
executions/month budget.

## Status

- [x] Phase 1 — shared scaffolding (env, data store, prompts, logger, adapter, harness, analyzer)
- [x] Phase 2 — pydantic-ai reference solution + chat frontend
- [x] Phase 3 — remaining 7 coded solutions
- [x] Phase 3b — platform proxies + stacks + build guides (repo side; platform flows are built in the UIs per docs/<slug>/build_guide.md)
- [x] Phase 4 — voice UI + openai-agents realtime bridge
- [x] Phase 5 — voice for all remaining solutions (3 native bridges + shared STT→agent→TTS wrapper)
