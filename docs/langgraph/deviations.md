# Deviations — langgraph

- GREETING/VERIFICATION are scripted (design intent): fewer free-text model calls than other solutions and the canonical greeting/verification playbooks are only partially exercised (classifier/extractor aux prompts used instead, versioned in prompts/).
- One extra structured-output model call per pre-verification turn (classifier/extractor) — annotated in token stats.
- Fallback model is the shared OpenAI FALLBACK_MODEL, not the design's cross-vendor Anthropic Sonnet chain (single-provider fairness; Anthropic variant left commented in nodes.py-adjacent docs).
- verify_identity is a plain in-node store call logged with the shared tool_call convention (not a model-callable tool) — per the design.
- Objection KB: native `InMemoryVectorStore` + OpenAI embeddings in vector mode (design-aligned); keyword mode/failures degrade to the shared engine.
- Voice: no native runtime; `-voice` arrives via the shared STT→agent→TTS bridge in phase 5 (design doc had voice as LiveKit stretch goal only).
