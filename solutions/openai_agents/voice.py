"""Native realtime voice bridge: RealtimeAgent ↔ the shared WS /voice protocol.

`python -m solutions.openai_agents.voice` serves ws://localhost:8204/voice.
The four state agents are mirrored as RealtimeAgents (same canonical
instructions, same store-backed tools, gated realtime handoffs); OpenAI's
semantic VAD owns turn-taking and barge-in. Wire format is 16 kHz PCM16;
OpenAI realtime speaks 24 kHz — resampling is centralized in shared/audio.py.
"""

import asyncio
import time
import uuid
from contextlib import asynccontextmanager

import uvicorn
from agents.realtime import RealtimeAgent, RealtimeRunner, realtime_handoff
from fastapi import FastAPI, WebSocket, WebSocketDisconnect

from data.rules import MAX_VERIFY_ATTEMPTS
from shared import voice_ws
from shared.audio import resample_pcm16
from shared.config import Config, load_config, voice_port
from shared.logging import JsonlLogger, bind_turn, log_event, unbind_turn
from shared.prompts import build_system_prompt
from solutions.openai_agents import tools
from solutions.openai_agents.context import CallContext

REALTIME_MODEL = "gpt-realtime-2.1"
TRANSCRIPTION_MODEL = "gpt-4o-mini-transcribe"
VOICE_NAME = "ash"
OPENAI_REALTIME_HZ = 24_000


def build_realtime_agents(config: Config) -> RealtimeAgent:
    """Mirror the text solution's agent graph for the realtime runtime."""
    closing = RealtimeAgent(
        name="Riley-Closing",
        instructions=build_system_prompt("CLOSING").text,
        tools=[tools.request_human_followup],
    )
    negotiation = RealtimeAgent(
        name="Riley-Negotiation",
        instructions=build_system_prompt("NEGOTIATION").text,
        tools=[
            tools.get_account_summary,
            tools.evaluate_offer,
            tools.objection_kb_search,
            tools.record_agreement,
            tools.log_cease_contact,
            tools.request_human_followup,
        ],
        handoffs=[realtime_handoff(closing)],
    )
    verification = RealtimeAgent(
        name="Riley-Verification",
        instructions=build_system_prompt("VERIFICATION").text,
        tools=[tools.verify_identity],
        handoffs=[
            realtime_handoff(negotiation, is_enabled=lambda ctx, agent: ctx.context.verified),
            realtime_handoff(
                closing,
                is_enabled=lambda ctx, agent: ctx.context.verify_attempts >= MAX_VERIFY_ATTEMPTS,
            ),
        ],
    )
    greeting = RealtimeAgent(
        name="Riley-Greeting",
        instructions=build_system_prompt("GREETING").text,
        handoffs=[realtime_handoff(verification), realtime_handoff(closing)],
    )
    return greeting


def _audio_bytes(event) -> bytes | None:
    """Dig PCM bytes out of a RealtimeAudio event (defensive across minors)."""
    payload = getattr(event, "audio", None)
    for candidate in (payload, getattr(payload, "data", None), getattr(event, "data", None)):
        if isinstance(candidate, (bytes, bytearray)):
            return bytes(candidate)
    return None


def create_voice_app(config: Config) -> FastAPI:
    @asynccontextmanager
    async def lifespan(app: FastAPI):
        app.state.logger = JsonlLogger(
            solution="openai-agents",
            runtime="embedded",
            mode="voice",
            model=REALTIME_MODEL,
            log_dir=config.log_dir,
        )
        try:
            yield
        finally:
            await app.state.logger.aclose()

    app = FastAPI(title="riley-openai-agents-voice", lifespan=lifespan)

    @app.websocket("/voice")
    async def voice(ws: WebSocket) -> None:
        await ws.accept()
        logger: JsonlLogger = app.state.logger
        session_id = f"voice-{uuid.uuid4().hex[:10]}"
        turn_counter = 0
        bound = bind_turn(logger, session_id=session_id, turn_id="t-0000")
        logger.emit(
            "session_start",
            session_id=session_id,
            payload={
                "realtime_model": REALTIME_MODEL,
                "transcription_model": TRANSCRIPTION_MODEL,
                "voice": VOICE_NAME,
                "wire_hz": voice_ws.VOICE_SAMPLE_RATE,
                "model_hz": OPENAI_REALTIME_HZ,
            },
        )
        await ws.send_text(voice_ws.control(voice_ws.TYPE_SESSION, session_id=session_id))

        context = CallContext(debtor_id="D-001", session_id=session_id)
        runner = RealtimeRunner(
            starting_agent=build_realtime_agents(config),
            config={
                "model_settings": {
                    "model_name": REALTIME_MODEL,
                    "voice": VOICE_NAME,
                    "input_audio_format": "pcm16",
                    "output_audio_format": "pcm16",
                    "input_audio_transcription": {"model": TRANSCRIPTION_MODEL},
                    "turn_detection": {"type": "semantic_vad", "interrupt_response": True},
                }
            },
        )
        session = await runner.run(context=context)

        speaking = False
        turn_started_at: float | None = None

        async def pump_client_to_model() -> None:
            while True:
                message = await ws.receive()
                if message.get("type") == "websocket.disconnect":
                    raise WebSocketDisconnect()
                if (data := message.get("bytes")) is not None:
                    await session.send_audio(
                        resample_pcm16(data, voice_ws.VOICE_SAMPLE_RATE, OPENAI_REALTIME_HZ)
                    )
                elif (text := message.get("text")) is not None:
                    control = voice_ws.parse_control(text)
                    if control and control.get("type") == voice_ws.TYPE_INTERRUPT:
                        await session.interrupt()

        async def pump_model_to_client() -> None:
            nonlocal speaking, turn_counter, turn_started_at
            async for event in session:
                kind = type(event).__name__
                if kind == "RealtimeAudio":
                    audio = _audio_bytes(event)
                    if not audio:
                        continue
                    if not speaking:
                        speaking = True
                        turn_counter += 1
                        turn_started_at = time.monotonic()
                        log_event("turn_start", {"turn": turn_counter})
                        log_event("first_token", {"ttft_ms": None, "degenerate": False})
                        await ws.send_text(voice_ws.control(voice_ws.TYPE_TURN_START))
                    await ws.send_bytes(
                        resample_pcm16(audio, OPENAI_REALTIME_HZ, voice_ws.VOICE_SAMPLE_RATE)
                    )
                elif kind == "RealtimeAudioEnd" and speaking:
                    speaking = False
                    log_event(
                        "turn_end",
                        {
                            "latency_ms": round((time.monotonic() - turn_started_at) * 1000, 1)
                            if turn_started_at
                            else None,
                            "interrupted": False,
                        },
                    )
                    await ws.send_text(voice_ws.control(voice_ws.TYPE_TURN_END))
                elif kind == "RealtimeAudioInterrupted":
                    if speaking:
                        speaking = False
                        log_event("turn_end", {"interrupted": True})
                    await ws.send_text(voice_ws.control(voice_ws.TYPE_INTERRUPT))
                elif kind == "RealtimeToolStart":
                    tool = getattr(event, "tool", None)
                    log_event("tool_call", {"tool": getattr(tool, "name", str(tool))})
                elif kind == "RealtimeHandoffEvent":
                    log_event(
                        "state_transition",
                        {
                            "from": getattr(getattr(event, "from_agent", None), "name", "?"),
                            "to": getattr(getattr(event, "to_agent", None), "name", "?"),
                            "reason": "realtime_handoff",
                        },
                    )
                elif kind == "RealtimeGuardrailTripped":
                    log_event("guardrail", {"kind": "realtime_guardrail"})
                elif kind == "RealtimeError":
                    log_event("error", {"type": "realtime_error", "detail": str(event)})

        pump_out = asyncio.create_task(pump_model_to_client(), name=f"rt-out-{session_id}")
        try:
            await pump_client_to_model()
        except WebSocketDisconnect:
            pass
        finally:
            pump_out.cancel()
            try:
                await pump_out
            except (asyncio.CancelledError, Exception):
                pass
            close = getattr(session, "close", None)
            if close is not None:
                try:
                    await close()
                except Exception:
                    pass
            if context.outcome:
                log_event("outcome", {"outcome": context.outcome})
            unbind_turn(bound)

    return app


def main() -> None:
    config = load_config()
    uvicorn.run(
        create_voice_app(config),
        host="127.0.0.1",
        port=voice_port("openai-agents"),
        log_level="info",
    )


if __name__ == "__main__":
    main()
