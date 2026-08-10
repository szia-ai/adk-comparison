"""Generic voice bridge: any chat backend gains a `-voice` target.

`python -m shared.voice_bridge --solution <slug>` serves the shared WS /voice
protocol on the solution's voice port (chat port + 100) and pipes each spoken
utterance through STT → the solution's OpenAI-compatible chat endpoint →
sentence-chunked TTS. Framework-free by construction (fairness rule 1): it
only speaks HTTP to the already-running chat backend.

Turn detection is server-side energy VAD (tunable); barge-in cancels the
in-flight response and sends the `interrupt` control. Speech model ids are
logged in every session_start per CLAUDE.md.
"""

import argparse
import asyncio
import re
import time
import uuid
from contextlib import suppress
from dataclasses import dataclass, field

import httpx
import uvicorn
from fastapi import FastAPI, WebSocket, WebSocketDisconnect
from openai import AsyncOpenAI

from shared import voice_ws
from shared.audio import pcm16_to_wav_bytes, resample_pcm16, rms_dbfs
from shared.config import SOLUTION_PORTS, SOLUTION_RUNTIME, Config, load_config, voice_port
from shared.logging import JsonlLogger, bind_turn, log_event, mask_pii, unbind_turn

TTS_HZ = 24_000  # OpenAI TTS pcm output rate
_SENTENCE_END = re.compile(r"(?<=[.!?])\s+")


@dataclass(frozen=True)
class VadConfig:
    """Energy-VAD tuning; defaults suit a quiet room with echo cancellation."""

    energy_threshold_dbfs: float = -42.0
    min_speech_ms: int = 250
    end_silence_ms: int = 700
    max_utterance_s: int = 30


@dataclass(frozen=True)
class VoiceBridgeConfig:
    """One bridge instance = one solution's voice target."""

    solution: str
    stt_model: str = "gpt-4o-mini-transcribe"  # alternative: whisper-1
    tts_model: str = "gpt-4o-mini-tts"
    tts_voice: str = "ash"
    vad: VadConfig = field(default_factory=VadConfig)


class EnergyVad:
    """Frame-by-frame utterance segmentation on RMS energy."""

    def __init__(self, config: VadConfig, sample_rate: int) -> None:
        self.config = config
        self.sample_rate = sample_rate
        self.in_speech = False
        self.speech_ms = 0.0
        self.silence_ms = 0.0
        self.buffer = bytearray()

    def feed(self, frame: bytes) -> bytes | None:
        """Consume one frame; returns the finished utterance when speech ends."""
        frame_ms = len(frame) / 2 / self.sample_rate * 1000
        loud = rms_dbfs(frame) >= self.config.energy_threshold_dbfs
        if not self.in_speech:
            if loud:
                self.speech_ms += frame_ms
                self.buffer.extend(frame)
                if self.speech_ms >= self.config.min_speech_ms:
                    self.in_speech = True
                    self.silence_ms = 0.0
            else:
                self.speech_ms = 0.0
                self.buffer.clear()
            return None
        self.buffer.extend(frame)
        self.silence_ms = 0.0 if loud else self.silence_ms + frame_ms
        max_ms = self.config.max_utterance_s * 1000
        if (
            self.silence_ms >= self.config.end_silence_ms
            or len(self.buffer) / 2 / (self.sample_rate / 1000) >= max_ms
        ):
            return self.flush()
        return None

    def flush(self) -> bytes | None:
        """Force-end the current utterance (push-to-talk turn_end)."""
        if not self.in_speech and self.speech_ms < self.config.min_speech_ms:
            self.buffer.clear()
            self.speech_ms = 0.0
            return None
        utterance = bytes(self.buffer)
        self.buffer.clear()
        self.in_speech = False
        self.speech_ms = 0.0
        self.silence_ms = 0.0
        return utterance or None

    @property
    def speech_started(self) -> bool:
        return self.in_speech


def sentence_chunks(buffer: str, *, final: bool) -> tuple[list[str], str]:
    """Split accumulated text into speakable sentences + the remainder."""
    parts = _SENTENCE_END.split(buffer)
    if final:
        return [p for p in parts if p.strip()], ""
    if len(parts) <= 1:
        return [], buffer
    return [p for p in parts[:-1] if p.strip()], parts[-1]


class _Turn:
    """One spoken response pipeline (STT → chat → TTS), cancellable for barge-in."""

    def __init__(self, bridge: "VoiceBridgeApp", ws: WebSocket, session_id: str, turn_id: str):
        self.bridge = bridge
        self.ws = ws
        self.session_id = session_id
        self.turn_id = turn_id
        self.first_audio_sent = False
        self.started = time.monotonic()

    async def run(self, utterance_pcm: bytes) -> None:
        config = self.bridge.config
        log_event("turn_start", {"utterance_ms": len(utterance_pcm) / 32})
        stt_started = time.monotonic()
        transcription = await self.bridge.openai.audio.transcriptions.create(
            model=config.stt_model,
            file=("utterance.wav", pcm16_to_wav_bytes(utterance_pcm, voice_ws.VOICE_SAMPLE_RATE)),
        )
        user_text = (transcription.text or "").strip()
        log_event(
            "model_call",
            {
                "model": config.stt_model,
                "kind": "stt",
                "latency_ms": round((time.monotonic() - stt_started) * 1000, 1),
            },
        )
        if not user_text:
            log_event("turn_end", {"reason": "empty_transcription"})
            return
        await self.ws.send_text(
            voice_ws.control(voice_ws.TYPE_TRANSCRIPT, role="user", text=mask_pii(user_text))
        )

        buffer = ""
        reply_parts: list[str] = []
        async with self.bridge.http.stream(
            "POST",
            f"http://127.0.0.1:{SOLUTION_PORTS[config.solution]}/v1/chat/completions",
            json={
                "messages": [{"role": "user", "content": user_text}],
                "stream": True,
                "session_id": self.session_id,
            },
        ) as response:
            response.raise_for_status()
            async for line in response.aiter_lines():
                if not line.startswith("data: ") or line == "data: [DONE]":
                    continue
                import json as _json

                delta = _json.loads(line[6:])["choices"][0]["delta"].get("content") or ""
                if not delta:
                    continue
                buffer += delta
                reply_parts.append(delta)
                sentences, buffer = sentence_chunks(buffer, final=False)
                for sentence in sentences:
                    await self._speak(sentence)
        sentences, _ = sentence_chunks(buffer, final=True)
        for sentence in sentences:
            await self._speak(sentence)

        if self.first_audio_sent:
            await self.ws.send_text(voice_ws.control(voice_ws.TYPE_TURN_END))
        reply = "".join(reply_parts)
        if reply:
            await self.ws.send_text(
                voice_ws.control(voice_ws.TYPE_TRANSCRIPT, role="assistant", text=mask_pii(reply))
            )
        log_event(
            "turn_end",
            {
                "latency_ms": round((time.monotonic() - self.started) * 1000, 1),
                "reply_text": reply,
                "interrupted": False,
            },
        )

    async def _speak(self, sentence: str) -> None:
        config = self.bridge.config
        tts_started = time.monotonic()
        speech = await self.bridge.openai.audio.speech.create(
            model=config.tts_model,
            voice=config.tts_voice,
            input=sentence,
            response_format="pcm",
        )
        pcm24 = await asyncio.to_thread(speech.read)
        log_event(
            "model_call",
            {
                "model": config.tts_model,
                "kind": "tts",
                "latency_ms": round((time.monotonic() - tts_started) * 1000, 1),
                "chars": len(sentence),
            },
        )
        pcm16k = resample_pcm16(pcm24, TTS_HZ, voice_ws.VOICE_SAMPLE_RATE)
        if not self.first_audio_sent:
            self.first_audio_sent = True
            await self.ws.send_text(voice_ws.control(voice_ws.TYPE_TURN_START))
            log_event(
                "first_token",
                {
                    "ttft_ms": round((time.monotonic() - self.started) * 1000, 1),
                    "degenerate": False,
                    "note": "wrapper voice: STT+chat+first-TTS serial path",
                },
            )
        frame_bytes = int(voice_ws.VOICE_SAMPLE_RATE * 2 * voice_ws.RECOMMENDED_FRAME_MS / 1000)
        for offset in range(0, len(pcm16k), frame_bytes):
            await self.ws.send_bytes(pcm16k[offset : offset + frame_bytes])


class VoiceBridgeApp:
    """Holds shared clients; builds the FastAPI app with the WS route."""

    def __init__(self, config: VoiceBridgeConfig, shared_config: Config) -> None:
        self.config = config
        self.shared_config = shared_config
        self.openai = AsyncOpenAI(api_key=shared_config.openai_api_key)
        self.http = httpx.AsyncClient(timeout=180.0)

    def build(self) -> FastAPI:
        app = FastAPI(title=f"riley-{self.config.solution}-voice")

        @app.on_event("shutdown")
        async def shutdown() -> None:
            await self.http.aclose()

        @app.websocket("/voice")
        async def voice(ws: WebSocket) -> None:
            await ws.accept()
            logger = JsonlLogger(
                solution=self.config.solution,
                runtime=SOLUTION_RUNTIME[self.config.solution],
                mode="voice",
                model=self.shared_config.default_model,
                log_dir=self.shared_config.log_dir,
            )
            session_id = f"voice-{uuid.uuid4().hex[:10]}"
            bound = bind_turn(logger, session_id=session_id, turn_id="t-0000")
            logger.emit(
                "session_start",
                session_id=session_id,
                payload={
                    "bridge": "shared.voice_bridge",
                    "stt_model": self.config.stt_model,
                    "tts_model": self.config.tts_model,
                    "tts_voice": self.config.tts_voice,
                    "chat_endpoint": f"127.0.0.1:{SOLUTION_PORTS[self.config.solution]}",
                    "vad": self.config.vad.__dict__,
                },
            )
            await ws.send_text(voice_ws.control(voice_ws.TYPE_SESSION, session_id=session_id))

            vad = EnergyVad(self.config.vad, voice_ws.VOICE_SAMPLE_RATE)
            turn_counter = 0
            active_task: asyncio.Task | None = None

            async def cancel_active(reason: str) -> None:
                nonlocal active_task
                if active_task is not None and not active_task.done():
                    active_task.cancel()
                    with suppress(asyncio.CancelledError):
                        await active_task
                    log_event("turn_end", {"interrupted": True, "reason": reason})
                    await ws.send_text(voice_ws.control(voice_ws.TYPE_INTERRUPT))
                active_task = None

            async def launch_turn(utterance: bytes) -> None:
                nonlocal active_task, turn_counter
                turn_counter += 1
                turn = _Turn(self, ws, session_id, f"t-{turn_counter:04d}")
                active_task = asyncio.create_task(
                    turn.run(utterance), name=f"voice-turn-{session_id}-{turn_counter}"
                )

            try:
                while True:
                    message = await ws.receive()
                    if message.get("type") == "websocket.disconnect":
                        break
                    if (data := message.get("bytes")) is not None:
                        if vad.speech_started is False and active_task and not active_task.done():
                            # possible barge-in — only once real speech confirms
                            pass
                        utterance = vad.feed(data)
                        if (
                            vad.speech_started
                            and active_task is not None
                            and not active_task.done()
                        ):
                            await cancel_active("barge_in")
                        if utterance:
                            await cancel_active("superseded")
                            await launch_turn(utterance)
                    elif (text := message.get("text")) is not None:
                        control = voice_ws.parse_control(text)
                        if not control:
                            continue
                        if control["type"] == voice_ws.TYPE_INTERRUPT:
                            await cancel_active("client_interrupt")
                        elif control["type"] == voice_ws.TYPE_TURN_END:
                            utterance = vad.flush()
                            if utterance:
                                await cancel_active("superseded")
                                await launch_turn(utterance)
            except WebSocketDisconnect:
                pass
            finally:
                await cancel_active("disconnect")
                unbind_turn(bound)
                await logger.aclose()

        return app


def main() -> None:
    parser = argparse.ArgumentParser(description="Generic STT→agent→TTS voice bridge.")
    parser.add_argument("--solution", required=True, help="Solution slug, e.g. pydantic-ai")
    args = parser.parse_args()
    if args.solution not in SOLUTION_PORTS:
        raise SystemExit(f"Unknown solution {args.solution!r}")
    shared_config = load_config()
    bridge = VoiceBridgeApp(VoiceBridgeConfig(solution=args.solution), shared_config)
    uvicorn.run(bridge.build(), host="127.0.0.1", port=voice_port(args.solution))


if __name__ == "__main__":
    main()
