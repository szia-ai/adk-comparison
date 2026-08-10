# Deviations — crewai

- No token streaming (`kickoff` returns whole replies): one delta per turn, TTFT flagged degenerate.
- `@persist` SQLite flow persistence replaced by handler-held state dumps + a fresh Flow per turn (the design's `kickoff(inputs={"id"})` rehydration semantics are underdocumented); documented as the durability option.
- Objection KB: native `Knowledge` (Chroma + OpenAI embeddings) queried from the tool in vector mode, one `StringKnowledgeSource` per entry (a single-file source would collapse into one chunk); agent-attached knowledge rejected — it fires on every kickoff and bypasses tool_call logging parity.
- Telemetry, AMP tracing, and event-bus listeners disabled/replaced by direct tool logging (comparison uses shared JSONL only).
- Reasoning effort not passed to the LLM (crewai's LLM wrapper exposes no stable knob for it); logged via the shared settings snapshot as configured-but-not-exposed.
- Outcome vocabulary normalized to the canonical set (design used `agreed`/`callback`).
- Greeting/identity handled via label/JSON helper calls instead of `response_format` typed replies (same information, fewer moving parts on 1.15).
