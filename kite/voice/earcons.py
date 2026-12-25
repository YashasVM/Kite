"""Short, quiet UI sounds for PipeWire. All synthesis happens at construction."""

import asyncio
import logging
import shutil

import numpy as np

from .tts import _notify

_RATE = 48_000
_PEAK = int(32767 * 10 ** (-18 / 20))
log = logging.getLogger(__name__)


def _pulse(ms: int, hz: float, overtone: float) -> np.ndarray:
    """A damped resonator with a short raised-cosine attack and smooth release."""
    t = np.arange(ms * _RATE // 1000) / _RATE
    attack = min(0.002, t[-1] / 8)
    envelope = np.sin(0.5 * np.pi * np.minimum(t / attack, 1)) ** 2
    envelope *= np.cos(0.5 * np.pi * np.maximum(t - attack, 0) / (t[-1] - attack)) ** 2
    phase = 2 * np.pi * hz * t
    return envelope * (np.sin(phase) + overtone * np.sin(2.03 * phase))


def _sound(ms: int, hz: float, second: float | None = None, *, overtone=0.09) -> bytes:
    wave = _pulse(ms, hz, overtone)
    if second is not None:
        tail = _pulse(ms * 3 // 5, second, overtone)
        wave[-len(tail):] += 0.85 * tail
    return np.rint(wave * (_PEAK / np.max(np.abs(wave)))).astype("<i2").tobytes()


class EarconPlayer:
    def __init__(self, enabled: bool = True):
        self.enabled = enabled
        self._pcm = {
            "arm": _sound(40, 880, 1380),
            "local_ok": _sound(24, 1740, overtone=0.15),
            "done": _sound(55, 590, 880),
            "undo": _sound(42, 980, 660),
            "error": _sound(45, 185, overtone=0.04),
            "cruise": _sound(18, 1150, overtone=0.05),
        }
        self._task: asyncio.Task | None = None
        self._next_play = 0.0

    async def play(self, name: str, *, on_playing=None) -> None:
        """Start playback without blocking the caller or queueing overlapping ticks."""
        pcm = self._pcm.get(name)
        now = asyncio.get_running_loop().time()
        if not self.enabled or not pcm or now < self._next_play:
            return
        if self._task is not None and not self._task.done():
            return
        if not shutil.which("pw-play"):
            return
        self._next_play = now + 0.075
        self._task = asyncio.create_task(self._play(pcm, on_playing))

    async def _play(self, pcm, on_playing):
        player = None
        try:
            await _notify(on_playing, True)
            player = await asyncio.create_subprocess_exec(
                "pw-play", "--raw", "--format=s16", "--channels=1", "--rate=48000",
                "--latency=10ms", "-", stdin=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.DEVNULL,
            )
            await asyncio.wait_for(player.communicate(pcm), timeout=1)
        except (OSError, TimeoutError):
            log.debug("Earcon playback unavailable", exc_info=True)
        finally:
            try:
                if player is not None and player.returncode is None:
                    try:
                        player.kill()
                    except ProcessLookupError:
                        pass
                    await player.wait()
            finally:
                await _notify(on_playing, False)
