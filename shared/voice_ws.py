"""The shared WS /voice protocol — single source of truth for every bridge.

Transport: one WebSocket per call.
- **Binary frames**: raw PCM16 little-endian, mono, 16 kHz, both directions,
  arbitrary chunking (20–60 ms recommended).
- **Text frames**: JSON control messages (see below). The schema evolves
  additively — receivers ignore unknown types/fields.

Server → client: ``session`` (once), ``turn_start``, ``turn_end``,
``interrupt`` (flush playback NOW), ``transcript`` (optional, PII-masked),
``error``. Client → server: ``interrupt``, ``turn_end`` (push-to-talk).
"""

import json
from typing import Any

VOICE_SAMPLE_RATE = 16_000  # PCM16 mono, both directions
RECOMMENDED_FRAME_MS = 40

TYPE_SESSION = "session"
TYPE_TURN_START = "turn_start"
TYPE_TURN_END = "turn_end"
TYPE_INTERRUPT = "interrupt"
TYPE_TRANSCRIPT = "transcript"
TYPE_ERROR = "error"

SERVER_TYPES = frozenset(
    {TYPE_SESSION, TYPE_TURN_START, TYPE_TURN_END, TYPE_INTERRUPT, TYPE_TRANSCRIPT, TYPE_ERROR}
)
CLIENT_TYPES = frozenset({TYPE_INTERRUPT, TYPE_TURN_END})


def control(message_type: str, **payload: Any) -> str:
    """Encode one control message (server side validates the type)."""
    if message_type not in SERVER_TYPES:
        raise ValueError(f"Unknown control type {message_type!r}")
    return json.dumps({"type": message_type, **payload}, ensure_ascii=False)


def parse_control(raw: str) -> dict | None:
    """Decode an inbound text frame; None for unparseable/unknown content."""
    try:
        message = json.loads(raw)
    except json.JSONDecodeError:
        return None
    if isinstance(message, dict) and message.get("type"):
        return message
    return None
