# Deviations — dify

- State machine emulated with conversation variables + IF/ELSE + Variable Assigner (no FSM primitive); transitions are canvas logic, not code.
- Business tools run in the repo's FastAPI tools API (port 8078) backed by the shared store — Dify calls HTTP; verification gating is server-side (401).
- Question Classifier adds one small-model call per turn (intent gate) + one on greeting turns — annotated in token stats.
- Objection KB uses Dify's Knowledge base (hybrid retrieval, Top K 3) instead of the shared keyword search; KB is not part of the DSL export.
- Proxy logs tool_call (from node_finished events) and usage (message_end) but no per-call model ids; state/outcome are read back from conversation variables once per turn.
- Model fallback is per-node (fail branch on the outcome extractor LLM node) — Agent and classifier nodes have no retry/fallback on this Dify version.
- Dify's node logs store raw I/O (no trace redaction on CE) — the proxy's masked JSONL is the only compliant record (design doc's honesty note).
