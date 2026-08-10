# Deviations — strands

- Single combined prompt (single-agent variant) instead of per-state prompts — inherent to the framework's one-agent design; state discipline enforced by PhaseGate instead of agent switching.
- OpenAI model class with the shared default instead of the design's Bedrock/Claude (no AWS account required); Bedrock left as a documented alternative.
- Negotiation-turn counting moved from `BeforeInvocationEvent` to the handler (uniform user-turn semantics; the hook counts model invocations).
- Negotiation cap normalized to the canonical `>= 6 ends the phase` (design's `> 6` was off by one).
- FileSessionManager (durable sessions) not enabled for comparison runs — in-process agents only; documented as the durability option.
- Model fallback chain not active (no built-in chain; hand-rolled hook swap documented but kept off to avoid retry-policy differences); design's fallback was Bedrock-specific.
- Objection KB: strands has no native local RAG primitive — shared embedding engine (`data/kb.py`, committed cache) in vector mode, label `shared-vector`; keyword mode preserves the design's lexical behavior.
- Cease-contact: deterministic handler precheck in addition to the design's model-initiated `end_call`.
