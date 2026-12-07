"""Helpers to make small WAV files for tests."""

import io
import wave


def wav(seconds: float = 1.0, rate: int = 16000, level: int = 0) -> bytes:
    buf = io.BytesIO()
    with wave.open(buf, "wb") as w:
        w.setnchannels(1)
        w.setsampwidth(2)
        w.setframerate(rate)
        sample = int(level).to_bytes(2, "little", signed=True)
        w.writeframes(sample * int(seconds * rate))
    return buf.getvalue()
