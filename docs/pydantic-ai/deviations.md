# Deviations — pydantic-ai

- Turn-level streaming (one delta per turn): structured outputs preclude prose token streaming; TTFT flagged `degenerate` in logs.
- `pydantic-ai-harness` guard package from the design doc does not exist on PyPI; replaced with deterministic `guards.py` (output regex guard + cease-contact precheck) — same enforcement points.
- Objection KB: native `Embedder` + in-memory cosine in vector mode (design-aligned); `KB_RETRIEVAL=keyword` reverts to the shared keyword baseline; any native failure degrades to the shared engine with an error log.
- Wrong-person / cease-contact / lockout goodbyes are scripted strings (no LLM), guaranteeing zero-disclosure endings; the design allowed an LLM closing line everywhere.
- Voice: none in this phase — pydantic-ai has no realtime API; a `-voice` target arrives via the shared STT→agent→TTS bridge in phase 5 (design doc said no voice target at all).
