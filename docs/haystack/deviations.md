# Deviations — haystack

- ConditionalRouter pipeline replaced by direct handler dispatch — the design's own documented fallback for 3.0 API churn; the Agent/tools/exit_conditions showcase is unchanged.
- Objection KB: native embedding retriever stack (InMemoryDocumentStore + OpenAI embedders + InMemoryEmbeddingRetriever) inside the plain `@tool` in vector mode — embeddings instead of the design's BM25, and no ComponentTool (it can't chain embedder→retriever); keyword mode/failures degrade to the shared engine.
- `record_agreement` persists to the shared store, not `fixtures/agreements.json`, and the `ConfirmationHook` human-approval gate is off (auto flow for comparable turn counts).
- Content tracing off (`HAYSTACK_CONTENT_TRACING_ENABLED` unset) — repo masking policy; design had it on with a log filter.
- Greeting/verification use scripted lines + classifier/extractor helper calls instead of full per-state Agents (fewer free-text surfaces pre-verification; same pattern as langgraph/crewai/MAF here).
- Negotiation token counts unavailable through the agent result — logged as null (annotated in usage stats).
