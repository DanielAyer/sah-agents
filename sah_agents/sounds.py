"""Short signal sounds, as 16 kHz mono 16-bit PCM (the format SaH passes to the phone)."""

from __future__ import annotations

import functools
import math
import struct
import wave
from pathlib import Path

RATE = 16000
ASSETS = Path(__file__).parent / "assets"


@functools.lru_cache(maxsize=None)
def sweep(ms: int = 140, f0: float = 1400.0, f1: float = 2600.0, volume: float = 0.3) -> bytes:
    """A generated rising sweep with soft edges (the original release sound)."""
    n = RATE * ms // 1000
    fade = max(1, RATE * 12 // 1000)          # 12 ms in and out, so it doesn't click
    out, phase = bytearray(), 0.0
    for i in range(n):
        f = f0 + (f1 - f0) * i / n
        phase += 2 * math.pi * f / RATE
        env = min(1.0, i / fade, (n - 1 - i) / fade)
        out += struct.pack("<h", int(32767 * volume * env * math.sin(phase)))
    return bytes(out)


@functools.lru_cache(maxsize=16)
def load(spec: str) -> bytes:
    """A bundled sound name ("chirp" = assets/chirp.wav), "sweep", a WAV path
    (mono 16 kHz 16-bit), or "" for silence."""
    if not spec:
        return b""
    if spec == "sweep":
        return sweep()
    bundled = ASSETS / f"{spec}.wav"
    path = bundled if bundled.exists() else Path(spec)
    with wave.open(str(path), "rb") as w:
        if (w.getnchannels(), w.getsampwidth(), w.getframerate()) != (1, 2, RATE):
            raise ValueError(f"{spec}: needs mono, 16-bit, {RATE} Hz")
        return w.readframes(w.getnframes())
