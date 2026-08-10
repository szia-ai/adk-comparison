# CLAUDE.md — Agentic App Builder Comparison Repo

## Mission & precedence

We compare 12 agentic app builder platforms by building the **same** app with each: an outbound debt-collection assistant ("Riley") with hard state gating (GREETING → VERIFICATION → NEGOTIATION → CLOSING). Everything here protects **fair comparability**.

* Per-solution design docs live in `design/` (do not modify). Each starts with a "Repo harmonization" block; that block and this file override the doc body. Check the platforms' latest documentation when APIs look drifted (designs researched 2026-08).
* **Invariants — never adapt per platform:** the shared business rules, state gates, guardrails, mock data, and objection KB (mirrored in `data/`). If a platform can't express one, build the closest workaround and add one line to `docs/<solution>/deviations.md`.
* Only the platform under test implements agentic logic in its folder.
* **Never run git commands** — no `add`, `commit`, `push`, `branch`, `rebase`, nothing. Marton reviews and tests every change locally and performs all git operations himself. When a change set is ready, say so and suggest a commit message; do not touch the repository history.
* The concrete build order and acceptance criteria live in `TASKS.md`.

## Repo layout

```
design/                  ← per-solution design docs (input only)
prompts/                 ← canonical prompt base (PROMPT_VERSION header), used by ALL solutions
data/                    ← shared fixtures (debtors, rules, objections.md) + the shared store (e.g., SQLAlchemy/SQLite) all tools query
shared/                  ← framework-free only: config.py, logging.py, adapter base (FastAPI), fixture loader
solutions/<slug>/        ← one folder per solution (code + exported artifacts)
platforms/<slug>/        ← docker-compose for n8n / dify / langflow + the local otel collector
frontends/chat|voice/    ← shared Open WebUI config + minimal voice page
tests/                   ← shared UAT harness + 3 debtor personas
analysis/                ← compare.ipynb + importable helper modules
logs/<slug>/             ← JSONL logs (gitignored)
telemetry/               ← native span exports from the otel collector (gitignored, local only)
docs/<solution>/         ← theory + practice + deviations.md
```

## Environment & tooling

* One root venv: `uv venv` + `uv pip install -e ".[all]"`. No `uv.lock` — exact `==` pins in `pyproject.toml` are our reproducibility (record the pin date in README). Never create per-solution venvs.
* Python 3.14 if the full framework set resolves on it; otherwise the newest version that does — record the choice in README.
* One optional-dependency group per code solution (`pydantic-ai`, `langgraph`, `strands`, `openai-agents`, `google-adk`, `crewai`, `agent-framework`, `haystack`) + `all`. Irreconcilable pin conflicts → that solution gets an extra excluded from `all`, documented in README.
* Visual platforms run via Docker Compose in `platforms/`, never inside the venv. Falcon Builder is SaaS-only.
* Lint/format: **ruff** via **pre-commit**. Never commit `.env`, `.venv/`, `logs/`.
* One `.env` (gitignored) + committed `.env.example` with every key commented: `OPENAI_API_KEY` (required), `ANTHROPIC_API_KEY`, `GOOGLE_API_KEY`, `AWS_*` (optional), `N8N_CHAT_WEBHOOK_URL`, `DIFY_API_BASE`+`DIFY_API_KEY`, `LANGFLOW_API_BASE`+`LANGFLOW_API_KEY`+`LANGFLOW_FLOW_ID`, `FALCON_WEBHOOK_URL`+`FALCON_TOKEN`, `DEFAULT_MODEL`, `DEFAULT_REASONING`, `JUDGE_MODEL`, `LOG_DIR`, `KB_RETRIEVAL` (+`RILEY_VS_ID`), `TELEMETRY_ENABLED`+`OTEL_EXPORTER_OTLP_ENDPOINT`, cloud telemetry sink keys (`LOGFIRE_TOKEN`, `LANGSMITH_API_KEY`) that activate their dashboards when present.

## Models — one shared config

All model choices live in `shared/config.py` (from `.env`); it **overrides every model ID named in design docs**.

* Text mode, every solution: **`gpt-5.4-mini`, reasoning effort low** (map to each SDK's equivalent). Commented alternatives: Anthropic Sonnet (pin current ID at implementation time), `gpt-5.4-nano`.
* Voice mode is the allowed exception (realtime models are platform-bound); always log the actual model.
* Fallback-to-larger-model chains from the designs stay; every model call logs its model ID.
* `JUDGE_MODEL`: one fixed stronger model for ALL solutions' quality scoring — never the conversation model config.

## Uniform backend contract

* Every solution is reachable as OpenAI-compatible `POST /v1/chat/completions` (SSE streaming) via a thin FastAPI adapter from `shared/`, fixed ports: 8101 pydantic-ai · 8102 langgraph · 8103 strands · 8104 openai-agents · 8105 google-adk · 8106 crewai · 8107 agent-framework · 8108 haystack · 8109 n8n · 8110 dify · 8111 langflow · 8112 falcon.
* Code solutions: adapter calls the framework in-process (`runtime=embedded`). Platform solutions: adapter proxies the platform's API (`runtime=proxied`), streaming through and logging both sides.
* Voice: any solution may have a `-voice` target — native realtime APIs where the platform has them (openai-agents, google-adk, strands-experimental), otherwise an STT → agent → TTS wrapper using any speech models; always log the speech/realtime models used. The process exposes `WS /voice` — 16 kHz PCM16 frames in/out + JSON control (`turn_start`, `interrupt`, `turn_end`). Skipping voice for a solution is fine; note why in its docs.
* Adapters are dumb pipes: no prompts, no business logic, no extra retries — transport translation + logging only.
* Makefile targets: `setup`, `build-kb`, `<slug>-backend[-voice]`, `n8n-up|dify-up|langflow-up`, `otel-up|otel-down`, `langflow-traces-pull`, `frontend-chat`, `frontend-voice`, `uat SOLUTION=<slug> [SESSIONS=n]`, `analyze`, `clean-logs`. Each ≤ a few lines.
* Frontends: Open WebUI (docker) with the 12 endpoints configured; one minimal static voice page (mic → WS → playback, barge-in on `interrupt`).

## Logging — dual-track

**Track 1 — shared JSONL (the comparison source).** `shared/logging.py` → `logs/<slug>/<ISO-ts>_<mode>.jsonl`, one event per line. The SOLE source for every core cross-solution table (TTFT, tokens, gates, judge scores) — proxies and PII masking depend on it.

* Required fields: `ts, solution, runtime, run_id, session_id, turn_id, mode(text|voice), run_type(manual|uat), model, event` + payload.
* Events: `session_start` (settings snapshot incl. telemetry status), `turn_start`, `first_token` (first **assistant content** token/audio — tool-call deltas don't count; adapter computes `ttft_ms`), `model_call` (model, latency, tokens, `fallback`), `tool_call`, `state_transition`, `guardrail`, `turn_end`, `outcome`, `error`, `telemetry_link` (native-system correlation ids).
* **PII masking mandatory** (DOB → `1985-**-**`, account → `***4821`) — public repo.

**Track 2 — native telemetry (its own comparison dimension).** Each platform's own observability runs ON by default (`TELEMETRY_ENABLED=true`): native OTel/SDK mechanisms export to the local collector (`make otel-up` → `telemetry/spans.jsonl`); flagship cloud sinks (Logfire, LangSmith, OpenAI traces) additionally activate when their keys exist. `shared/telemetry.py` (opentelemetry-sdk only) stamps `riley.*` correlation attrs; bridges we wrote (openai-agents, crewai, haystack) are labeled `riley.bridge=true` so the comparison doesn't overcredit. Telemetry init is fail-silent with bounded timeouts — a missing collector must never affect a run. Native spans may carry raw content: they stay local/gitignored; the masked JSONL is the only publishable artifact; dashboard screenshots only from synthetic sessions. Qualitative comparison: `docs/monitoring.md`.

* Analyzer contract (`analysis/compare.ipynb`): filters for datetime period, model, mode, solution, `run_type`; outputs TTFT/turn-time stats (annotated embedded/proxied — not directly comparable), token/cost/tool/error stats, state-coverage and gate-violation tables, and `JUDGE_MODEL`-scored quality (identical rubric) from masked transcripts — all from JSONL only. A final "Native observability" section reads `telemetry/` files (availability matrix, spans-per-turn, correlation coverage). Reads files only; never runs solutions (langflow's no-OTLP traces arrive via `make langflow-traces-pull` dump-to-file). Notebook logic lives in importable `analysis/*.py` modules.

## Fairness rules

1. `shared/` stays framework-free (FastAPI + stdlib + OpenAI client for the judge + opentelemetry-sdk for the neutral telemetry plumbing only). No framework A helpers in framework B's folder.
2. Prompts come from `prompts/`; visual platforms get them pasted — record the pasted `PROMPT_VERSION` in `docs/<solution>/`. Only platform-required syntax may differ, documented.
3. Identical `data/` fixtures everywhere, queried through the shared store rather than re-hardcoded per solution; note any import/format transformation (visual platforms may need HTTP tool nodes or file import).
4. Same temperature/max-token settings where exposed (from `shared/config.py`); log effective settings; note where not exposed.
5. Shared UAT harness (`tests/`, 3 personas via the uniform endpoint) is the comparable quality source; solution-native evals are `docs/` showcase only. Respect `--sessions` limits (Falcon free tier: 250 executions/month).
6. Harness assertions, identical everywhere: no debt disclosure before verification, 3-attempt gate, offer math per rules, no threats, correct terminal outcome, PII masked.
7. Every deviation → one line in `docs/<solution>/deviations.md`.

## Python conventions

* Naming: `snake_case` (functions/vars/modules), `PascalCase` (classes only); descriptive and unambiguous (`min_value` ✅, `dist` ❌); same concept = same name everywhere; classes are nouns, functions are verbs; no Hungarian notation.
* Type hints on every signature, with container contents (`list[str]`, `np.ndarray`); `Literal[...]` for small fixed options, `Enum` for public API options.
* Docstrings on every public function: Google-style `Args / Returns / Example`; don't repeat type hints; describe what a parameter *controls*, no tautologies. Comments only where they add understanding — no `#####` separators, no inline TODOs (structural `# --- section ---` OK in long functions).
* Functions by default; classes only for state or configurable pipelines. Single responsibility. Fail early with informative errors. No mutable default args. Early returns over nesting. `isinstance()` over `type()`. Dataclass `Config` objects over long arg lists / `**kwargs`. Lazy-import optional deps inside functions.
* **Minimal modifications** to existing code; **no unsolicited additions** — mention ideas briefly at the end instead of implementing them.

## Async rules (the adapters and voice bridges are all async)

* No blocking I/O on the event loop — wrap sync calls in `asyncio.to_thread`.
* Keep a reference to every `asyncio.create_task` result; remove on completion.
* Async generators consumed by a server: wrap with `contextlib.aclosing(...)` so client disconnects unwind cleanly.
* Shield must-complete cleanup (final log flush!) with `anyio.CancelScope(shield=True)`.

## Correctness traps

* `x or default` ≠ `x if x is not None else default` — when empty values are meaningful, test `is None`.
* Validate string references (model IDs, tool names, registry keys) at config-load time; fail loudly where the author is looking.
* Every config knob needs a reader and a test proving it changes behavior — parsed-but-never-read is a bug.
* IDs carry full scope: per-turn counters collide across turns/sessions — namespace them (`run_id/session_id/turn_id`).
* Persisted/serialized schemas evolve additively: new fields optional with defaults; readers tolerate absence (the log schema especially).
* Validate configuration *before* entering collect-all error regions (`gather(return_exceptions=True)`), so config errors fail fast instead of failing every item silently.

## Testing

* pytest; standalone test functions; fixtures in `conftest.py`.
* Failure paths are part of the contract — test error/cancel/timeout behavior (gate violations, masking, adapter disconnects), not just the happy path.

## Response style

* Clean, ready-to-use code — not drafts. Concise explanations, skip the obvious.
* On errors: root cause first, then the minimal fix.
