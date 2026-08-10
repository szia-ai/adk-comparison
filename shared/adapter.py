"""Uniform OpenAI-compatible backend adapter shared by all 12 solutions.

`create_adapter_app` wraps a solution's `TurnHandler` in a FastAPI app exposing
``POST /v1/chat/completions`` (SSE streaming + non-streaming), ``GET
/v1/models``, ``GET /health``, and a ``WS /voice`` stub. The adapter is a dumb
pipe: transport translation + logging only — no prompts, no business logic, no
retries (CLAUDE.md fairness rule).

Session identity for the stateless chat-completions protocol, in priority
order: ``X-Session-Id`` header (UAT harness) → ``session_id`` body field
(voice bridge) → message-prefix-hash chain (Open WebUI continuity; editing an
old message forks a new session — documented limitation).
"""

import asyncio
import hashlib
import json
import time
import uuid
from collections import OrderedDict
from collections.abc import AsyncIterator
from contextlib import aclosing, asynccontextmanager
from dataclasses import dataclass, field
from typing import Protocol

from fastapi import FastAPI, Request, WebSocket
from fastapi.responses import JSONResponse, StreamingResponse

from shared import telemetry
from shared.config import DEFAULT_DEBTOR_ID, SOLUTION_RUNTIME, Config
from shared.logging import JsonlLogger, bind_turn, unbind_turn
from shared.prompts import prompt_version

VOICE_SAMPLE_RATE = 16_000  # PCM16 mono, both directions on WS /voice
MAX_SESSIONS = 512


@dataclass(frozen=True)
class TurnRequest:
    """Everything a solution needs to run one conversation turn."""

    session_id: str
    turn_id: str
    user_text: str
    messages: list[dict]
    is_new_session: bool
    debtor_id: str
    stream: bool


@dataclass(frozen=True)
class TurnDone:
    """Optional terminal item a handler yields when the call reached an outcome."""

    outcome: str | None = None


class TurnHandler(Protocol):
    """The contract every solution implements behind the shared adapter.

    ``handle_turn`` yields assistant-content deltas as ``str`` (tool-call and
    JSON tokens must never be yielded — they don't count as first token) and
    may end with one ``TurnDone``. Semantic events are logged via
    ``shared.logging.log_event`` from inside framework hooks, not yielded.
    """

    slug: str
    streaming_native: bool

    async def start(self) -> None: ...
    async def stop(self) -> None: ...
    def handle_turn(self, request: TurnRequest) -> AsyncIterator[str | TurnDone]: ...


@dataclass
class _Session:
    session_id: str
    debtor_id: str
    run_type: str
    turn_counter: int = 0
    started: bool = False
    lock: asyncio.Lock = field(default_factory=asyncio.Lock)


class SessionRegistry:
    """Maps transport hints to stable session ids (LRU-bounded)."""

    def __init__(self) -> None:
        self._sessions: OrderedDict[str, _Session] = OrderedDict()
        self._prefix_to_session: OrderedDict[str, str] = OrderedDict()

    @staticmethod
    def prefix_hash(messages: list[dict]) -> str:
        canonical = json.dumps(
            [(m.get("role", ""), str(m.get("content", "")).strip()) for m in messages],
            ensure_ascii=False,
        )
        return hashlib.sha256(canonical.encode()).hexdigest()[:16]

    def resolve(
        self, *, explicit_id: str | None, messages: list[dict], debtor_id: str, run_type: str
    ) -> _Session:
        """Find or create the session for a request (see module docstring)."""
        session_id = explicit_id
        if session_id is None:
            session_id = self._prefix_to_session.get(self.prefix_hash(messages[:-1]))
        if session_id is None:
            session_id = f"s-{uuid.uuid4().hex[:12]}"
        session = self._sessions.get(session_id)
        if session is None:
            session = _Session(session_id=session_id, debtor_id=debtor_id, run_type=run_type)
            self._sessions[session_id] = session
            while len(self._sessions) > MAX_SESSIONS:
                self._sessions.popitem(last=False)
        self._sessions.move_to_end(session_id)
        return session

    def register_continuation(self, messages: list[dict], final_text: str, session_id: str) -> None:
        """Re-key the session under the history the client will send next turn."""
        next_prefix = self.prefix_hash([*messages, {"role": "assistant", "content": final_text}])
        self._prefix_to_session[next_prefix] = session_id
        while len(self._prefix_to_session) > MAX_SESSIONS * 4:
            self._prefix_to_session.popitem(last=False)


def _extract_user_text(messages: list[dict]) -> str:
    for message in reversed(messages):
        if message.get("role") == "user":
            content = message.get("content", "")
            if isinstance(content, list):  # OpenAI content-parts form
                return " ".join(
                    part.get("text", "") for part in content if part.get("type") == "text"
                )
            return str(content)
    raise ValueError("Request contains no user message")


def _chunk(model: str, delta: dict, finish_reason: str | None = None) -> str:
    body = {
        "id": f"chatcmpl-{uuid.uuid4().hex[:24]}",
        "object": "chat.completion.chunk",
        "created": int(time.time()),
        "model": model,
        "choices": [{"index": 0, "delta": delta, "finish_reason": finish_reason}],
    }
    return f"data: {json.dumps(body, ensure_ascii=False)}\n\n"


def create_adapter_app(handler: TurnHandler, config: Config) -> FastAPI:
    """Build the uniform FastAPI app around a solution's turn handler.

    Args:
        handler: The solution's ``TurnHandler`` implementation.
        config: Loaded shared configuration (models, log dir, settings).
    """
    slug = handler.slug
    runtime = SOLUTION_RUNTIME[slug]
    model_name = f"riley-{slug}"
    registry = SessionRegistry()

    @asynccontextmanager
    async def lifespan(app: FastAPI):
        app.state.logger = JsonlLogger(
            solution=slug,
            runtime=runtime,
            mode="text",
            model=config.default_model,
            log_dir=config.log_dir,
        )
        try:
            await handler.start()
            yield
        finally:
            try:
                await handler.stop()
            finally:
                telemetry.flush()
                # The final log flush must happen even if handler.stop() fails.
                await app.state.logger.aclose()

    app = FastAPI(title=f"riley-{slug}", lifespan=lifespan)

    def _settings_snapshot() -> dict:
        return {
            "model": config.default_model,
            "reasoning": config.default_reasoning,
            "fallback_model": config.fallback_model,
            "temperature": config.temperature,
            "max_tokens": config.max_tokens,
            "prompt_version": prompt_version(),
            "kb_retrieval": config.kb_retrieval,
            "telemetry": telemetry.get_status(slug),
            "streaming_native": handler.streaming_native,
        }

    async def _run_turn(
        logger: JsonlLogger, session: _Session, request: TurnRequest, received: float
    ) -> AsyncIterator[str | TurnDone]:
        """Drive one handler turn, emitting transport events around the deltas."""
        if not session.started:
            session.started = True
            logger.emit(
                "session_start",
                session_id=session.session_id,
                run_type=session.run_type,
                payload=_settings_snapshot() | {"debtor_id": request.debtor_id},
            )
        logger.emit(
            "turn_start",
            session_id=session.session_id,
            turn_id=request.turn_id,
            run_type=session.run_type,
            payload={"user_text": request.user_text},
        )
        token = bind_turn(
            logger,
            session_id=session.session_id,
            turn_id=request.turn_id,
            run_type=session.run_type,
        )
        first_token_seen = False
        outcome: str | None = None
        parts: list[str] = []
        interrupted = True
        try:
            async with aclosing(handler.handle_turn(request)) as deltas:
                async for item in deltas:
                    if isinstance(item, TurnDone):
                        outcome = item.outcome
                        yield item
                        continue
                    if not item:
                        continue
                    if not first_token_seen:
                        first_token_seen = True
                        logger.emit(
                            "first_token",
                            session_id=session.session_id,
                            turn_id=request.turn_id,
                            run_type=session.run_type,
                            payload={
                                "ttft_ms": round((time.monotonic() - received) * 1000, 1),
                                "degenerate": not handler.streaming_native,
                            },
                        )
                    parts.append(item)
                    yield item
            interrupted = False
        except Exception as exc:
            logger.emit(
                "error",
                session_id=session.session_id,
                turn_id=request.turn_id,
                run_type=session.run_type,
                payload={"type": type(exc).__name__, "detail": str(exc)},
            )
            raise
        finally:
            unbind_turn(token)
            if outcome is not None:
                logger.emit(
                    "outcome",
                    session_id=session.session_id,
                    turn_id=request.turn_id,
                    run_type=session.run_type,
                    payload={"outcome": outcome},
                )
            logger.emit(
                "turn_end",
                session_id=session.session_id,
                turn_id=request.turn_id,
                run_type=session.run_type,
                payload={
                    "latency_ms": round((time.monotonic() - received) * 1000, 1),
                    # reply_text (masked by the logger) lets the analyzer rebuild
                    # transcripts for judge scoring without a second data source
                    "reply_text": "".join(parts),
                    "interrupted": interrupted,
                    "outcome": outcome,
                },
            )
            if not interrupted:
                registry.register_continuation(request.messages, "".join(parts), session.session_id)

    app.state.run_turn = _run_turn  # test hook: interruption contract is asserted directly

    def _bad_request(message: str) -> JSONResponse:
        return JSONResponse(
            {"error": {"message": message, "type": "invalid_request_error"}}, status_code=400
        )

    @app.post("/v1/chat/completions")
    async def chat_completions(request: Request):
        received = time.monotonic()
        if request.headers.get("x-openwebui-task"):
            # Frontend housekeeping calls (title/tags) — answer blandly, log nothing.
            return JSONResponse(_completion_body("OK", model_name))
        try:
            body = await request.json()
        except Exception:
            return _bad_request("request body is not valid JSON")
        if not isinstance(body, dict):
            return _bad_request("request body must be a JSON object")
        messages = body.get("messages")
        if not isinstance(messages, list) or not messages:
            return _bad_request("'messages' must be a non-empty list")
        try:
            user_text = _extract_user_text(messages)
        except ValueError as exc:
            return _bad_request(str(exc))
        stream = bool(body.get("stream", False))
        run_type = "uat" if request.headers.get("x-run-type", "").lower() == "uat" else "manual"
        session = registry.resolve(
            explicit_id=request.headers.get("x-session-id") or body.get("session_id"),
            messages=messages,
            debtor_id=request.headers.get("x-debtor-id") or DEFAULT_DEBTOR_ID,
            run_type=run_type,
        )
        logger: JsonlLogger = app.state.logger

        async def locked_turn() -> AsyncIterator[str | TurnDone]:
            # The lock must live inside the generator: for streaming responses
            # the route returns before Starlette consumes the body, so a lock
            # held only in the route would not serialize turns of one session.
            async with session.lock:
                session.turn_counter += 1
                turn = TurnRequest(
                    session_id=session.session_id,
                    turn_id=f"t-{session.turn_counter:04d}",
                    user_text=user_text,
                    messages=messages,
                    is_new_session=not session.started,
                    debtor_id=session.debtor_id,
                    stream=stream,
                )
                async with aclosing(_run_turn(logger, session, turn, received)) as items:
                    async for item in items:
                        yield item

        if not stream:
            parts: list[str] = []
            async with aclosing(locked_turn()) as items:
                async for item in items:
                    if isinstance(item, str):
                        parts.append(item)
            return JSONResponse(_completion_body("".join(parts), model_name))

        async def sse() -> AsyncIterator[str]:
            yield _chunk(model_name, {"role": "assistant", "content": ""})
            async with aclosing(locked_turn()) as items:
                async for item in items:
                    if isinstance(item, str):
                        yield _chunk(model_name, {"content": item})
            yield _chunk(model_name, {}, finish_reason="stop")
            yield "data: [DONE]\n\n"

        return StreamingResponse(sse(), media_type="text/event-stream")

    @app.get("/v1/models")
    async def models():
        return {
            "object": "list",
            "data": [{"id": model_name, "object": "model", "owned_by": slug, "created": 0}],
        }

    @app.get("/health")
    async def health():
        return {
            "solution": slug,
            "runtime": runtime,
            "model": config.default_model,
            "prompt_version": prompt_version(),
            "kb_retrieval": config.kb_retrieval,
            "telemetry": telemetry.get_status(slug),
        }

    @app.websocket("/voice")
    async def voice_stub(ws: WebSocket):
        # Real bridges land in later phases; the frame contract is fixed now.
        await ws.accept()
        await ws.send_json({"type": "error", "message": f"voice not implemented for {slug}"})
        await ws.close(code=1011)

    return app


def _completion_body(text: str, model: str) -> dict:
    return {
        "id": f"chatcmpl-{uuid.uuid4().hex[:24]}",
        "object": "chat.completion",
        "created": int(time.time()),
        "model": model,
        "choices": [
            {
                "index": 0,
                "message": {"role": "assistant", "content": text},
                "finish_reason": "stop",
            }
        ],
        "usage": {"prompt_tokens": 0, "completion_tokens": 0, "total_tokens": 0},
    }
