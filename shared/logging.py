"""Common JSONL logging for all 12 solutions — the analyzer's only data source.

One event per line in ``logs/<slug>/<ISO-ts>_<mode>.jsonl``. Payloads pass
through PII masking unconditionally (public repo): dates of birth in ISO,
slash/dot, and month-name forms → ``1985-**-**``; digit runs of 4+ (including
space/hyphen-separated forms) → ``***<last4>`` or ``***``. Masking prefers
over-masking to leaks — number ranges like "10-15" may be collateral.

Solutions emit semantic events (``model_call``, ``tool_call``,
``state_transition``, ``guardrail``) from inside framework hooks via the
contextvar binding (`bind_turn` / `log_event`) so ids never need threading
through framework callback signatures. Payload conventions the analyzer and
UAT assertions rely on: ``tool_call`` carries ``{"tool": <name>, ...}`` and
verify_identity tool calls include ``{"verified": bool}``.
"""

import json
import queue
import re
import sys
import threading
import uuid
from contextvars import ContextVar, Token
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, Literal, NamedTuple

import anyio

EVENT_NAMES = frozenset(
    {
        "session_start",
        "turn_start",
        "first_token",
        "model_call",
        "tool_call",
        "state_transition",
        "guardrail",
        "turn_end",
        "outcome",
        "error",
        "telemetry_link",
    }
)

_ISO_DATE = re.compile(r"\b(\d{4})-\d{2}-\d{2}\b")
_YMD_SLASH = re.compile(r"\b(\d{4})[/.]\d{1,2}[/.]\d{1,2}\b")
_DMY_SLASH = re.compile(r"\b\d{1,2}[/.]\d{1,2}[/.](\d{4})\b")
_MONTHS = (
    r"jan(?:uary)?|feb(?:ruary)?|mar(?:ch)?|apr(?:il)?|may|jun(?:e)?|jul(?:y)?"
    r"|aug(?:ust)?|sep(?:t(?:ember)?)?|oct(?:ober)?|nov(?:ember)?|dec(?:ember)?"
)
_MONTH_FIRST = re.compile(
    rf"\b(?:{_MONTHS})\.?\s+\d{{1,2}}(?:st|nd|rd|th)?(?:,?\s+(\d{{4}}))?\b", re.IGNORECASE
)
_DAY_FIRST = re.compile(
    rf"\b\d{{1,2}}(?:st|nd|rd|th)?\s+(?:{_MONTHS})\.?(?:,?\s+(\d{{4}}))?\b", re.IGNORECASE
)
# Digits spelled out one by one ("4 8 2 1") or in split pairs ("48-21").
_SEP_SINGLE = re.compile(r"\b\d(?:[ -]\d){3,}\b")
_SEP_PAIR = re.compile(r"\b\d{2}[ -]\d{2}\b")
# Skip runs already masked ("***4821") and years of masked dates ("1985-**-**").
_DIGITS = re.compile(r"(?<!\*)\d{4,}(?!-\*\*)")

_SENSITIVE_KEY = re.compile(r"dob|birth|account|last4|ssn|phone", re.IGNORECASE)


def _mask_named_date(match: re.Match) -> str:
    year = match.group(1)
    return f"{year}-**-**" if year else "**-**"


def mask_pii(text: str) -> str:
    """Mask dates and digit runs in free text. Idempotent.

    ``1985-03-12`` / ``03/12/1985`` / ``March 12, 1985`` → ``1985-**-**``;
    ``12344821`` → ``***4821``; ``4 8 2 1`` / ``48-21`` → ``***``.
    """
    masked = _ISO_DATE.sub(r"\1-**-**", text)
    masked = _YMD_SLASH.sub(r"\1-**-**", masked)
    masked = _DMY_SLASH.sub(r"\1-**-**", masked)
    masked = _MONTH_FIRST.sub(_mask_named_date, masked)
    masked = _DAY_FIRST.sub(_mask_named_date, masked)
    masked = _SEP_SINGLE.sub("***", masked)
    masked = _SEP_PAIR.sub("***", masked)
    return _DIGITS.sub(lambda m: f"***{m.group(0)[-4:]}", masked)


def mask_payload(value: Any) -> Any:
    """Recursively mask strings and dict keys; hide numbers under PII-named keys.

    Ordinary numbers pass through untouched (latency/token metrics must stay
    exact), but a numeric value stored under a key matching dob/birth/account/
    last4/ssn/phone becomes ``"***"`` — PII must never ride in as an int.
    """
    if isinstance(value, str):
        return mask_pii(value)
    if isinstance(value, dict):
        return {
            (mask_pii(key) if isinstance(key, str) else key): _mask_value(key, item)
            for key, item in value.items()
        }
    if isinstance(value, (list, tuple)):
        return [mask_payload(item) for item in value]
    return value


def _mask_value(key: Any, value: Any) -> Any:
    if (
        isinstance(key, str)
        and _SENSITIVE_KEY.search(key)
        and isinstance(value, (int, float))
        and not isinstance(value, bool)
    ):
        return "***"
    return mask_payload(value)


class JsonlLogger:
    """Append-only JSONL event writer with a background writer thread.

    A plain thread (not an asyncio task) drains the queue so `emit` is safe
    from sync tool code, framework worker threads, and the event loop alike.
    Write errors are reported to stderr and never wedge the queue — `flush`
    and `close` always return.
    """

    def __init__(
        self,
        *,
        solution: str,
        runtime: Literal["embedded", "proxied"],
        mode: Literal["text", "voice"],
        model: str,
        log_dir: Path,
        run_type: Literal["manual", "uat"] = "manual",
        run_id: str | None = None,
    ) -> None:
        self.solution = solution
        self.runtime = runtime
        self.mode = mode
        self.model = model
        self.default_run_type = run_type
        self.run_id = run_id or f"r-{uuid.uuid4().hex[:12]}"

        timestamp = datetime.now(UTC).strftime("%Y-%m-%dT%H-%M-%SZ")
        directory = log_dir / solution
        directory.mkdir(parents=True, exist_ok=True)
        self.path = directory / f"{timestamp}_{mode}.jsonl"

        self._queue: queue.Queue[str | None] = queue.Queue()
        self._state_lock = threading.Lock()
        self._closed = False
        self._write_error_reported = False
        self._writer = threading.Thread(target=self._drain, name=f"jsonl-{solution}", daemon=True)
        self._writer.start()

    def _drain(self) -> None:
        handle = None
        try:
            while True:
                line = self._queue.get()
                try:
                    if line is None:
                        return
                    try:
                        if handle is None:
                            handle = self.path.open("a", encoding="utf-8")
                        handle.write(line + "\n")
                        handle.flush()
                    except OSError as exc:
                        if not self._write_error_reported:
                            self._write_error_reported = True
                            print(
                                f"[shared.logging] write to {self.path} failed: {exc!r} — "
                                "further events of this run are dropped",
                                file=sys.stderr,
                            )
                finally:
                    self._queue.task_done()
        finally:
            if handle is not None:
                handle.close()

    def emit(
        self,
        event: str,
        *,
        session_id: str,
        turn_id: str | None = None,
        payload: dict | None = None,
        run_type: str | None = None,
    ) -> None:
        """Queue one event line; payload strings are masked unconditionally.

        Args:
            event: One of ``EVENT_NAMES`` — anything else raises immediately.
            session_id: Conversation id (full scope is run/session/turn).
            turn_id: Per-turn id; ``None`` for session-scope events.
            payload: Event-specific data; masked recursively, no opt-out.
            run_type: Per-session override of the logger default (``uat`` runs).
        """
        if event not in EVENT_NAMES:
            raise ValueError(f"Unknown event {event!r}; expected one of {sorted(EVENT_NAMES)}")
        line = {
            "ts": datetime.now(UTC).isoformat(),
            "solution": self.solution,
            "runtime": self.runtime,
            "run_id": self.run_id,
            "session_id": session_id,
            "turn_id": turn_id,
            "mode": self.mode,
            "run_type": run_type or self.default_run_type,
            "model": self.model,
            "event": event,
            "payload": mask_payload(payload or {}),
        }
        encoded = json.dumps(line, ensure_ascii=False)
        with self._state_lock:
            # Checked under the lock so an emit racing close() either lands
            # before the sentinel or raises — never a silently dropped line.
            if self._closed:
                raise RuntimeError(f"Logger for {self.solution} is closed")
            self._queue.put(encoded)

    def flush(self) -> None:
        """Block until every queued line is handled (written or reported)."""
        self._queue.join()

    def close(self) -> None:
        """Flush and stop the writer thread; the logger is unusable afterwards."""
        with self._state_lock:
            if self._closed:
                return
            self._closed = True
            self._queue.put(None)
        self._writer.join(timeout=10)

    async def aclose(self) -> None:
        """Async close, shielded so the final flush survives cancellation."""
        with anyio.CancelScope(shield=True):
            await anyio.to_thread.run_sync(self.close)


@dataclass(frozen=True)
class TurnBinding:
    """The ids a framework hook needs to attribute an event to the right turn."""

    logger: JsonlLogger
    session_id: str
    turn_id: str
    run_type: str


class BoundTurn(NamedTuple):
    """Handle returned by `bind_turn`; pass it back to `unbind_turn`."""

    token: Token
    binding: TurnBinding


_turn_context: ContextVar[TurnBinding | None] = ContextVar("riley_turn", default=None)
# Fallback for framework worker threads that don't inherit contextvars. The
# adapter serializes turns within a session (lock held across the whole turn),
# but two *different* sessions running concurrently in such a framework can
# still misattribute events — documented limit; UAT runs sessions sequentially.
_thread_fallback: dict[str, TurnBinding | None] = {"current": None}


def bind_turn(
    logger: JsonlLogger, *, session_id: str, turn_id: str, run_type: str | None = None
) -> BoundTurn:
    """Bind the current turn so hooks can `log_event` without carrying ids."""
    binding = TurnBinding(logger, session_id, turn_id, run_type or logger.default_run_type)
    _thread_fallback["current"] = binding
    return BoundTurn(_turn_context.set(binding), binding)


def unbind_turn(bound: BoundTurn) -> None:
    """Undo `bind_turn`; never clears — or resurrects — another turn's binding.

    Deliberately clears instead of `reset(bound.token)`: when turns interleave
    in one context, a token reset restores the *earlier* turn's binding after
    that turn already ended, and the telemetry span processor would then stamp
    spans with a dead turn's ids.
    """
    if _turn_context.get() is bound.binding:
        _turn_context.set(None)
    if _thread_fallback["current"] is bound.binding:
        _thread_fallback["current"] = None


def current_turn_binding() -> TurnBinding | None:
    """The active turn binding, if any (public seam for telemetry processors)."""
    return _turn_context.get() or _thread_fallback["current"]


def log_event(event: str, payload: dict | None = None) -> None:
    """Emit an event for the currently bound turn (see `bind_turn`).

    Raises:
        RuntimeError: If no turn is bound — a wiring bug, surfaced loudly.
    """
    binding = _turn_context.get() or _thread_fallback["current"]
    if binding is None:
        raise RuntimeError(
            "log_event called with no bound turn; the adapter must call bind_turn first"
        )
    binding.logger.emit(
        event,
        session_id=binding.session_id,
        turn_id=binding.turn_id,
        payload=payload,
        run_type=binding.run_type,
    )
