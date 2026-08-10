# Deviations — agent-framework

- Installed as `agent-framework-core` + `agent-framework-openai` subpackages — the `agent-framework` metapackage conflicts with modern fastapi and pulls pre-release Azure deps (README rationale).
- Turn-level streaming: replies travel as request_info payloads; no token stream (TTFT flagged degenerate).
- Greeting classification and identity extraction use JSON-in-prompt + defensive parsing instead of a `response_format` kwarg (unverified on 1.13); the negotiation agent uses the real tool loop.
- Fallback = full-call rerun on the larger model instead of the design's result-override middleware (which only works non-streaming); logged with `fallback=True`.
- `record_agreement` human-approval mode (`approval_mode="always_require"`) not enabled — auto flow for comparable turn counts.
- Checkpoint storage off for comparison runs (pickle-based; durability isn't scored).
- Objection KB: MAF core has no local RAG primitive — shared embedding engine (`data/kb.py`) in vector mode, label `shared-vector`; keyword mode as fallback.
- Voice: none (design: Azure Voice Live documented path only); `-voice` via the shared STT→agent→TTS bridge in phase 5.
