# Deviations — google-adk

- Text mode runs OpenAI through `LiteLlm` per the harmonization rule (design body defaulted to Gemini); Gemini appears only in the phase-5 voice bridge — the allowed model exception.
- Model fallback plugin not active: the design's `FallbackModelPlugin` replayed onto `gemini-pro`; a cross-provider replay via LiteLLM adds retry-policy differences, so failures surface as logged errors instead (fallback documented, off).
- `evaluate_offer` takes an explicit `deferral_days` (the design overloaded `amount` to carry deferral days).
- Sessions: `InMemorySessionService` for comparison runs; `DatabaseSessionService` (sqlite+aiosqlite) documented as the durable option.
- Negotiation-turn cap counted in the handler (uniform user-turn semantics) and normalized to `>= 6` (design's `> 6` was off by one).
- Objection KB: ADK's RAG is Vertex-only — shared embedding engine (`data/kb.py`) in vector mode, label `shared-vector`; keyword mode as fallback.
- Cease-contact: deterministic handler precheck in addition to the `log_cease_contact` tool.
