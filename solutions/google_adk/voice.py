"""Native voice bridge: Gemini Live (run_live) ↔ the shared WS /voice protocol.

`python -m solutions.google_adk.voice` serves ws://localhost:8205/voice.
This is the repo's one allowed voice-model exception: the realtime model is
Gemini native audio (GOOGLE_API_KEY required) — always logged. Live mode uses
a flattened single agent (custom-agent dispatch is limited under run_live);
the callback gates and store-backed tools stay identical.
"""

import asyncio
import time
import uuid
from contextlib import asynccontextmanager, suppress

import uvicorn
from fastapi import FastAPI, WebSocket, WebSocketDisconnect
from google.adk.agents import LlmAgent
from google.adk.agents.live_request_queue import LiveRequestQueue
from google.adk.agents.run_config import RunConfig, StreamingMode
from google.adk.runners import Runner
from google.adk.sessions import InMemorySessionService
from google.genai import types

from data import store
from shared import voice_ws
from shared.audio import resample_pcm16
from shared.config import Config, load_config, voice_port
from shared.logging import JsonlLogger, bind_turn, log_event, unbind_turn
from shared.prompts import build_system_prompt
from solutions.google_adk import tools
from solutions.google_adk.guardrails import gate_protected_tools

LIVE_MODEL = "gemini-2.5-flash-native-audio-preview-12-2025"
GEMINI_OUT_HZ = 24_000  # Gemini Live emits 24 kHz; accepts 16 kHz input
APP_NAME = "riley-collections-voice"
USER_ID = "debtor"


def build_live_agent() -> LlmAgent:
    """One flattened agent: all playbooks in a single instruction (live-mode limit)."""
    return LlmAgent(
        name="riley_live",
        model=LIVE_MODEL,
        instruction=build_system_prompt(None).text.replace("{debtor_name}", "Alex Johnson"),
        tools=[
            tools.confirm_right_party,
            tools.verify_identity,
            tools.get_account_summary,
            tools.evaluate_offer,
            tools.objection_kb_search,
            tools.record_agreement,
            tools.request_human_followup,
            tools.log_cease_contact,
        ],
        before_tool_callback=gate_protected_tools,
    )


def create_voice_app(config: Config) -> FastAPI:
    session_service = InMemorySessionService()
    runner = Runner(app_name=APP_NAME, agent=build_live_agent(), session_service=session_service)

    @asynccontextmanager
    async def lifespan(app: FastAPI):
        app.state.logger = JsonlLogger(
            solution="google-adk",
            runtime="embedded",
            mode="voice",
            model=LIVE_MODEL,
            log_dir=config.log_dir,
        )
        try:
            yield
        finally:
            await app.state.logger.aclose()

    app = FastAPI(title="riley-google-adk-voice", lifespan=lifespan)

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
                "realtime_model": LIVE_MODEL,
                "wire_hz": voice_ws.VOICE_SAMPLE_RATE,
                "model_out_hz": GEMINI_OUT_HZ,
                "note": "allowed voice-model exception (Gemini Live)",
            },
        )
        await ws.send_text(voice_ws.control(voice_ws.TYPE_SESSION, session_id=session_id))

        debtor_name = store.get_debtor_name("D-001")
        await session_service.create_session(
            app_name=APP_NAME,
            user_id=USER_ID,
            session_id=session_id,
            state={
                "call_state": "GREETING",
                "debtor_id": "D-001",
                "debtor_name": debtor_name,
                "session_id": session_id,
                "verified": False,
                "verify_attempts": 0,
            },
        )
        queue = LiveRequestQueue()
        run_config = RunConfig(
            streaming_mode=StreamingMode.BIDI,
            response_modalities=["AUDIO"],
            input_audio_transcription=types.AudioTranscriptionConfig(),
            output_audio_transcription=types.AudioTranscriptionConfig(),
        )

        speaking = False
        turn_started: float | None = None

        async def pump_model_to_client() -> None:
            nonlocal speaking, turn_started
            async for event in runner.run_live(
                user_id=USER_ID,
                session_id=session_id,
                live_request_queue=queue,
                run_config=run_config,
            ):
                if getattr(event, "interrupted", False) and speaking:
                    speaking = False
                    log_event("turn_end", {"interrupted": True})
                    await ws.send_text(voice_ws.control(voice_ws.TYPE_INTERRUPT))
                content = getattr(event, "content", None)
                for part in getattr(content, "parts", None) or []:
                    blob = getattr(part, "inline_data", None)
                    if blob is not None and getattr(blob, "data", None):
                        if not speaking:
                            speaking = True
                            turn_started = time.monotonic()
                            log_event("turn_start", {})
                            log_event("first_token", {"ttft_ms": None, "degenerate": False})
                            await ws.send_text(voice_ws.control(voice_ws.TYPE_TURN_START))
                        await ws.send_bytes(
                            resample_pcm16(blob.data, GEMINI_OUT_HZ, voice_ws.VOICE_SAMPLE_RATE)
                        )
                    text = getattr(part, "text", None)
                    if text and getattr(part, "function_call", None) is None:
                        role = "assistant" if getattr(content, "role", "") != "user" else "user"
                        await ws.send_text(
                            voice_ws.control(voice_ws.TYPE_TRANSCRIPT, role=role, text=text)
                        )
                if getattr(event, "turn_complete", False) and speaking:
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

        pump = asyncio.create_task(pump_model_to_client(), name=f"adk-live-{session_id}")
        try:
            while True:
                message = await ws.receive()
                if message.get("type") == "websocket.disconnect":
                    break
                if (data := message.get("bytes")) is not None:
                    queue.send_realtime(types.Blob(data=data, mime_type="audio/pcm;rate=16000"))
                elif (text := message.get("text")) is not None:
                    control = voice_ws.parse_control(text)
                    if control and control.get("type") == voice_ws.TYPE_INTERRUPT:
                        # Gemini Live handles VAD-driven barge-in itself; a manual
                        # interrupt just flushes client playback (page-side).
                        pass
        except WebSocketDisconnect:
            pass
        finally:
            with suppress(Exception):
                queue.close()
            pump.cancel()
            with suppress(asyncio.CancelledError, Exception):
                await pump
            unbind_turn(bound)

    return app


def main() -> None:
    config = load_config()
    if not config.google_api_key:
        raise SystemExit("GOOGLE_API_KEY is required for the Gemini Live voice bridge")
    uvicorn.run(
        create_voice_app(config),
        host="127.0.0.1",
        port=voice_port("google-adk"),
        log_level="info",
    )


if __name__ == "__main__":
    main()
