# Deviations — n8n

- No streaming: the Chat Trigger responds when the last node finishes (structured output parsing needs full replies) — proxy synthesizes one SSE chunk, TTFT degenerate.
- Proxy logs carry no model_call/tool_call events (webhook returns only reply+state+outcome); token counts and tool traces live in n8n's execution log only.
- Rules constants transcribed into `wf_evaluate_offer`'s Code node (2.x task-runner Code nodes read neither env nor files); fixtures embedded via the generated seed workflow.
- Objection KB served by the in-memory Simple Vector Store (re-ingest after restart) with OpenAI embeddings — not the shared store's keyword search.
- Simple Memory (window 12) resets on n8n restart; the `sessions` Data Table survives.
- Per-state transitions proposed by the model (`next_state` field) and enforced by the Code-node legality gate — prompt+code rather than structural tool scoping.
