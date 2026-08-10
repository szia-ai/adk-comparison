# Deviations — langflow

- State machine implemented in the repo's 7 custom Python components + per-session JSON files under RILEY_DATA_DIR (no platform state primitive); rules constants transcribed into evaluate_offer/record_agreement components (components can't import repo modules).
- Fixtures reach the platform via the bind-mounted riley_data directory (`make langflow-up` copies from data/); the KB is ingested once through the KB Loader flow (default Chroma + embeddings, not the shared keyword search).
- No native model fallback — escalation is a manual canvas/model swap (design honesty note); fallback never fires in comparison runs.
- Proxy logs turn events + streamed tokens only; component/tool spans stay in Langflow's DB-backed traces (on-platform).
- Outcome/state are written to state files, not returned by the run API — the outcome event appears in shared logs only if surfaced via the flow's end payload; the UAT reads state files as ground truth (see build guide §7).
- Langflow stores raw messages in its DB (no trace-level PII redaction) — local/ephemeral instance only; the proxy's masked JSONL is the compliant record.
