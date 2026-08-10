"""Offline tests for the shared voice plumbing (audio, protocol, VAD, chunking)."""

import math
import struct

import pytest

from shared.audio import pcm16_to_wav_bytes, resample_pcm16, rms_dbfs
from shared.voice_bridge import EnergyVad, VadConfig, sentence_chunks
from shared.voice_ws import VOICE_SAMPLE_RATE, control, parse_control


def _tone(sample_rate: int, ms: int, amplitude: float = 0.5, hz: int = 440) -> bytes:
    count = int(sample_rate * ms / 1000)
    samples = [
        int(amplitude * 32767 * math.sin(2 * math.pi * hz * i / sample_rate)) for i in range(count)
    ]
    return struct.pack(f"<{count}h", *samples)


def _silence(sample_rate: int, ms: int) -> bytes:
    return b"\x00\x00" * int(sample_rate * ms / 1000)


def test_resample_lengths_and_identity():
    tone24 = _tone(24_000, 100)
    down = resample_pcm16(tone24, 24_000, 16_000)
    assert abs(len(down) // 2 - 1600) <= 2
    up = resample_pcm16(down, 16_000, 24_000)
    assert abs(len(up) // 2 - 2400) <= 4
    assert resample_pcm16(tone24, 24_000, 24_000) == tone24
    assert resample_pcm16(b"", 24_000, 16_000) == b""


def test_resample_preserves_energy_roughly():
    tone = _tone(24_000, 200)
    down = resample_pcm16(tone, 24_000, 16_000)
    assert abs(rms_dbfs(tone) - rms_dbfs(down)) < 1.5


def test_wav_wrapper_header():
    pcm = _tone(16_000, 50)
    wav = pcm16_to_wav_bytes(pcm, 16_000)
    assert wav[:4] == b"RIFF" and wav[8:12] == b"WAVE"
    assert len(wav) > len(pcm)


def test_rms_dbfs_scale():
    assert rms_dbfs(_silence(16_000, 20)) <= -100
    loud = rms_dbfs(_tone(16_000, 20, amplitude=0.5))
    quiet = rms_dbfs(_tone(16_000, 20, amplitude=0.05))
    assert loud > quiet > -60


def test_vad_segments_an_utterance():
    vad = EnergyVad(VadConfig(min_speech_ms=100, end_silence_ms=200), VOICE_SAMPLE_RATE)
    frame_ms = 40
    utterance = None
    for _ in range(10):  # 400 ms of speech
        assert vad.feed(_tone(VOICE_SAMPLE_RATE, frame_ms)) is None
    for _ in range(6):  # 240 ms of silence → end of utterance
        result = vad.feed(_silence(VOICE_SAMPLE_RATE, frame_ms))
        if result:
            utterance = result
            break
    assert utterance is not None
    assert len(utterance) >= len(_tone(VOICE_SAMPLE_RATE, 300))
    assert vad.speech_started is False


def test_vad_ignores_short_blips():
    vad = EnergyVad(VadConfig(min_speech_ms=250, end_silence_ms=200), VOICE_SAMPLE_RATE)
    assert vad.feed(_tone(VOICE_SAMPLE_RATE, 40)) is None  # 40ms blip
    for _ in range(10):
        assert vad.feed(_silence(VOICE_SAMPLE_RATE, 40)) is None
    assert vad.flush() is None


def test_sentence_chunking():
    sentences, rest = sentence_chunks("Hello there. How are", final=False)
    assert sentences == ["Hello there."] and rest == "How are"
    sentences, rest = sentence_chunks("How are you today?", final=True)
    assert sentences == ["How are you today?"] and rest == ""
    sentences, rest = sentence_chunks("no end yet", final=False)
    assert sentences == [] and rest == "no end yet"


def test_control_roundtrip_and_unknown_tolerance():
    frame = control("turn_start")
    assert parse_control(frame) == {"type": "turn_start"}
    assert parse_control('{"type": "future_thing", "x": 1}')["type"] == "future_thing"
    assert parse_control("not json") is None
    with pytest.raises(ValueError):
        control("bogus_type")
