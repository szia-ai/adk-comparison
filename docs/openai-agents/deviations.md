# Deviations — openai-agents

- Input guardrail is a deterministic regex, not the design's LLM classifier agent (which would add one model call per turn — cost/latency fairness); injection resistance is unchanged.
- Objection KB: hosted `FileSearchTool` when `RILEY_VS_ID` is provisioned (scripts/build_kb.py hosted) and KB_RETRIEVAL=vector; otherwise the shared embedding engine. Hosted retrieval is logged from run items under the uniform tool name with `retrieval: hosted-file-search`; the design's RILEY_LOCAL_KB flag is replaced by the shared KB_RETRIEVAL knob; the voice bridge keeps the function tool. In hosted mode one platform-required line is appended to the negotiation instructions mapping the prompts' `objection_kb_search` reference onto the built-in `file_search` tool name.
- Negotiation turn counting moved from the `evaluate_offer` tool to the turn driver (uniform semantics: +1 per user turn in NEGOTIATION).
- `RECOMMENDED_PROMPT_PREFIX` is prepended to the canonical prompts (SDK-required handoff glue; only platform-required syntax difference).
- Agreements persist to the shared store, not the design's `data/outcomes.jsonl`.
- Cease-contact handled by a deterministic precheck (plus the `log_cease_contact` tool when raised mid-negotiation); design relied on tool-only.
