"""Deterministic tiny PCM sources for tests/examples; no generated production audio."""

from __future__ import annotations

import io
import struct
import wave


def square_wav(sample_frames: int, level: int, half_period: int, rate: int = 8000) -> bytes:
    if not 0 < sample_frames <= rate * 300:
        raise ValueError("sample_frames out of range")
    if not 0 < level <= 32767 or not 0 < half_period <= rate:
        raise ValueError("invalid square-wave fixture")
    payload = bytearray()
    for index in range(sample_frames):
        sample = level if (index // half_period) % 2 == 0 else -level
        payload.extend(struct.pack("<h", sample))
    output = io.BytesIO()
    with wave.open(output, "wb") as stream:
        stream.setnchannels(1)
        stream.setsampwidth(2)
        stream.setframerate(rate)
        stream.writeframes(payload)
    return output.getvalue()


def audio_sources() -> dict[str, bytes]:
    return {
        "audio/narration.wav": square_wav(24_000, 5_000, 18),
        "audio/music.wav": square_wav(32_000, 7_000, 36),
        "audio/sfx.wav": square_wav(4_000, 9_000, 6),
    }
