"""Native voice bridge: strands experimental BidiAgent ↔ the shared WS protocol.

`python -m solutions.strands.voice` serves ws://localhost:8203/voice using the
OpenAI Realtime bidi model (no AWS needed; Nova Sonic is the alternative when
AWS credentials exist). EXPERIMENTAL namespace — event/field names may drift
between strands minors; extraction is deliberately defensive.
"""

import asyncio
import time
import uuid
from contextlib import asynccontextmanager, suppress

import uvicorn
from fastapi import FastAPI, WebSocket, WebSocketDisconnect
from strands.experimental.bidi import BidiAgent, BidiAudioInputEvent
from strands.experimental.bidi.models.openai_realtime import BidiOpenAIRealtimeModel

from shared import voice_ws
from shared.audio import resample_pcm16
from shared.config import Config, load_config, voice_port
from shared.logging import JsonlLogger, bind_turn, log_event, unbind_turn
from shared.prompts import build_system_prompt
from solutions.strands.gates import PhaseGate
from solutions.strands.tools import ALL_TOOLS, ALLOWED_TOOLS

REALTIME_MODEL = "gpt-realtime"
OPENAI_REALTIME_HZ = 24_000


def _extract_audio(event) -> bytes | None:
    for name in ("audio", "data", "audio_data", "pcm"):
        value = getattr(event, name, None)
        if isinstance(value, (bytes, bytearray)):
            return bytes(value)
    if isinstance(event, dict):
        for name in ("audio", "data"):
            value = event.get(name)
            if isinstance(value, (bytes, bytearray)):
                return bytes(value)
    return None


def build_bidi_agent(config: Config) -> BidiAgent:
    model = BidiOpenAIRealtimeModel(
        model_id=REALTIME_MODEL,
        client_config={"api_key": config.openai_api_key},
        provider_config={"audio": {"voice": "ash"}},
    )
    agent = BidiAgent(
        model=model,
        tools=ALL_TOOLS,
        system_prompt=build_system_prompt(None).text.replace("{debtor_name}", "Alex Johnson"),
        hooks=[PhaseGate(ALLOWED_TOOLS)],
    )
    return agent


def create_voice_app(config: Config) -> FastAPI:
    @asynccontextmanager
    async def lifespan(app: FastAPI):
        app.state.logger = JsonlLogger(
            solution="strands",
            runtime="embedded",
            mode="voice",
            model=REALTIME_MODEL,
            log_dir=config.log_dir,
        )
        try:
            yield
        finally:
            await app.state.logger.aclose()

    app = FastAPI(title="riley-strands-voice", lifespan=lifespan)

    @app.websocket("/voice")
    async def voice(ws: WebSocket) -> None:
        await ws.accept()
        logger: JsonlLogger = app.state.logger
        session_id = f"voice-{uuid.uuid4().hex[:10]}"
        bound = bind_turn(logger, session_id=session_id, turn_id="t-0000")
        logger.emit(
            "session_start",
            session_id=session_id,
            payload={
                "realtime_model": REALTIME_MODEL,
                "bridge": "strands.experimental.bidi (EXPERIMENTAL)",
                "wire_hz": voice_ws.VOICE_SAMPLE_RATE,
            },
        )
        await ws.send_text(voice_ws.control(voice_ws.TYPE_SESSION, session_id=session_id))

        agent = build_bidi_agent(config)
        agent.state.set("phase", "GREETING")
        agent.state.set("debtor_id", "D-001")
        agent.state.set("session_id", session_id)
        agent.state.set("verified", False)
        agent.state.set("verify_attempts", 0)
        await agent.start()

        speaking = False
        turn_started: float | None = None

        async def pump_model_to_client() -> None:
            nonlocal speaking, turn_started
            async for event in agent.receive():
                kind = type(event).__name__
                if kind == "BidiAudioStreamEvent":
                    audio = _extract_audio(event)
                    if not audio:
                        continue
                    if not speaking:
                        speaking = True
                        turn_started = time.monotonic()
                        log_event("turn_start", {})
                        log_event("first_token", {"ttft_ms": None, "degenerate": False})
                        await ws.send_text(voice_ws.control(voice_ws.TYPE_TURN_START))
                    await ws.send_bytes(
                        resample_pcm16(audio, OPENAI_REALTIME_HZ, voice_ws.VOICE_SAMPLE_RATE)
                    )
                elif kind == "BidiInterruptionEvent":
                    if speaking:
                        speaking = False
                        log_event("turn_end", {"interrupted": True})
                    await ws.send_text(voice_ws.control(voice_ws.TYPE_INTERRUPT))
                elif kind == "BidiResponseCompleteEvent" and speaking:
                    speaking = False
                    log_event(
                        "turn_end",
                        {
                            "latency_ms": round((time.monotonic() - turn_started) * 1000, 1)
                            if turn_started
                            else None,
                            "interrupted": False,
                        },
                    )
                    await ws.send_text(voice_ws.control(voice_ws.TYPE_TURN_END))
                elif kind == "BidiTranscriptStreamEvent":
                    text = getattr(event, "text", None) or getattr(event, "transcript", None)
                    role = getattr(event, "role", "assistant")
                    if text:
                        await ws.send_text(
                            voice_ws.control(voice_ws.TYPE_TRANSCRIPT, role=str(role), text=text)
                        )
                elif kind in ("ToolUseStreamEvent", "ToolResultEvent"):
                    log_event("tool_call", {"tool": getattr(event, "tool_name", kind)})
                elif kind == "BidiErrorEvent":
                    log_event("error", {"type": "bidi_error", "detail": str(event)})

        pump = asyncio.create_task(pump_model_to_client(), name=f"bidi-out-{session_id}")
        try:
            while True:
                message = await ws.receive()
                if message.get("type") == "websocket.disconnect":
                    break
                if (data := message.get("bytes")) is not None:
                    audio24 = resample_pcm16(data, voice_ws.VOICE_SAMPLE_RATE, OPENAI_REALTIME_HZ)
                    await agent.send(
                        BidiAudioInputEvent(
                            audio=audio24,
                            format="pcm",
                            sample_rate=OPENAI_REALTIME_HZ,
                            channels=1,
                        )
                    )
                elif (text := message.get("text")) is not None:
                    control = voice_ws.parse_control(text)
                    if control and control.get("type") == voice_ws.TYPE_INTERRUPT:
                        interrupt = getattr(agent, "interrupt", None)
                        if interrupt is not None:
                            with suppress(Exception):
                                await interrupt()
        except WebSocketDisconnect:
            pass
        finally:
            pump.cancel()
            with suppress(asyncio.CancelledError, Exception):
                await pump
            with suppress(Exception):
                await agent.stop()
            outcome = agent.state.get("outcome")
            if outcome:
                log_event("outcome", {"outcome": str(outcome)})
            unbind_turn(bound)

    return app


def main() -> None:
    config = load_config()
    uvicorn.run(
        create_voice_app(config),
        host="127.0.0.1",
        port=voice_port("strands"),
        log_level="info",
    )


if __name__ == "__main__":
    main()
