"""Short local alarm sound for a scheduled notice when cloud speech is unavailable."""

import io
import math
import struct
import wave
from functools import lru_cache


@lru_cache(maxsize=1)
def alarm_chime() -> bytes:
    """Generate a soft two-note chime twice as mono PCM, without a network dependency."""
    rate = 22050
    audio = io.BytesIO()
    with wave.open(audio, "wb") as wav:
        wav.setparams((1, 2, rate, 0, "NONE", "not compressed"))
        for _ in range(2):
            for hz in (523.25, 784.0):
                samples = bytearray()
                for index in range(int(rate * 0.65)):
                    t = index / rate
                    envelope = min(t / 0.02, 1, (0.65 - t) / 0.06) * math.exp(-3.2 * t)
                    value = 14000 * envelope * math.sin(math.tau * hz * t)
                    samples.extend(struct.pack("<h", round(value)))
                wav.writeframes(samples)
            wav.writeframes(bytes(rate))
    return audio.getvalue()
