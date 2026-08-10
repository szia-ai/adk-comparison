"""Stdlib-only PCM16 helpers (audioop was removed in Python 3.13).

All resampling in the repo goes through here so sample-rate mistakes stay in
one file: the wire protocol is 16 kHz; OpenAI realtime and TTS speak 24 kHz.
"""

import io
import math
import struct
import wave


def resample_pcm16(data: bytes, src_hz: int, dst_hz: int) -> bytes:
    """Linear-interpolation resample of mono PCM16 (good enough for speech).

    Args:
        data: Raw little-endian PCM16 mono bytes.
        src_hz: Source sample rate.
        dst_hz: Target sample rate.
    """
    if src_hz == dst_hz or not data:
        return data
    samples = struct.unpack(f"<{len(data) // 2}h", data[: len(data) // 2 * 2])
    src_count = len(samples)
    dst_count = max(1, int(src_count * dst_hz / src_hz))
    out = []
    for i in range(dst_count):
        position = i * (src_count - 1) / max(1, dst_count - 1)
        left = math.floor(position)
        right = min(left + 1, src_count - 1)
        fraction = position - left
        value = samples[left] * (1 - fraction) + samples[right] * fraction
        out.append(int(max(-32768, min(32767, value))))
    return struct.pack(f"<{len(out)}h", *out)


def pcm16_to_wav_bytes(pcm: bytes, sample_rate: int) -> bytes:
    """Wrap raw PCM16 mono in a WAV container (for STT uploads)."""
    buffer = io.BytesIO()
    with wave.open(buffer, "wb") as wav:
        wav.setnchannels(1)
        wav.setsampwidth(2)
        wav.setframerate(sample_rate)
        wav.writeframes(pcm)
    return buffer.getvalue()


def rms_dbfs(frame: bytes) -> float:
    """RMS level of a PCM16 frame in dBFS (for energy-based VAD)."""
    count = len(frame) // 2
    if count == 0:
        return -120.0
    samples = struct.unpack(f"<{count}h", frame[: count * 2])
    mean_square = sum(s * s for s in samples) / count
    if mean_square <= 0:
        return -120.0
    return 20 * math.log10(math.sqrt(mean_square) / 32768.0)
