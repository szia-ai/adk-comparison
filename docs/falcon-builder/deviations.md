# Deviations — falcon-builder

- SaaS-only, no workflow export: reproducibility = this build guide + screenshots + Skill zips + recorded URLs (fairness rule 7 applies to the whole folder).
- No streaming on webhooks — proxy synthesizes one SSE chunk, TTFT degenerate; token counts/tool traces live only in Falcon's run drawer (no OTel export exists).
- UAT capped at SESSIONS=1 by default (250 executions/month; ~15–25 executions per session).
- Rules constants pasted verbatim into the evaluate-offer / record-agreement Code nodes; debtors seeded into an external Postgres (ids alex-1/sam-2, balances in cents).
- Objection KB in Falcon's managed knowledge store (Top K 3) instead of the shared keyword search.
- Model fallback is a manual Condition → second AI Prompt pattern (no native chain); scripted replies cover all pre-verification turns.
- PII masking must happen in-workflow (PHI/PII redaction is Enterprise-only); the proxy's masked JSONL is the comparison record.
