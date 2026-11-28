"""The last half minute of mic audio from the device, for wake-word turns.

There the realtime session transcribes what's said itself, and now and then in the
wrong language (see transcribe.py). This audio is what gets a second opinion then.
Active mode and the mic test take their audio before it gets here.
"""

from __future__ import annotations

import time
from collections import deque

import numpy as np

KEEP_S = 30.0


class RecentMic:
    def __init__(self) -> None:
        self._chunks: deque[tuple[float, bytes]] = deque()
        self.rate = 16000

    def add(self, pcm: bytes, rate: int) -> None:
        """16-bit mono audio as it arrives."""
        now = time.monotonic()
        self.rate = rate
        self._chunks.append((now, pcm))
        while now - self._chunks[0][0] > KEEP_S:
            self._chunks.popleft()

    def since(self, t: float) -> np.ndarray:
        """What arrived after time.monotonic() was t, as floats from -1 to 1."""
        pcm = b"".join(chunk for at, chunk in self._chunks if at > t)
        return np.frombuffer(pcm, dtype="<i2").astype(np.float32) / 32768


RECENT_MIC = RecentMic()
