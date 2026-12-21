"""Optional local Piper speech output via PipeWire."""

import asyncio
import inspect
import logging
import re
import shutil
from pathlib import Path

log = logging.getLogger(__name__)
_TTS_DIR = Path.home() / ".local/share/skydive/tts"
MODEL = _TTS_DIR / "en_US-ryan-medium.onnx" if (_TTS_DIR / "en_US-ryan-medium.onnx").is_file() else _TTS_DIR / "en_US-amy-low.onnx"


def clean_text(text: str) -> str:
    text = re.sub(r"```.*?```", " ", text, flags=re.S)
    text = re.sub(r"!?\[([^]]+)\]\([^)]+\)", r"\1", text)
    text = re.sub(r"(?m)^[ \t]*(?:#{1,6}|>|[-*+•]|\d+[.)])[ \t]+", "", text)
    text = re.sub(r"https?://\S+|[*`~]|(?<!\w)_+|_+(?!\w)", "", text)
    return " ".join(text.split())


async def _notify(callback, active):
    if callback:
        result = callback(active)
        if inspect.isawaitable(result):
            await result


class LocalTts:
    def __init__(self, enabled: bool = True, *, model_path=MODEL):
        self.model_path = Path(model_path)
        self.enabled = enabled and self.model_path.is_file() and bool(shutil.which("pw-play"))
        self._voice = None
        self._loading = asyncio.Lock()
        self._speaking = asyncio.Lock()
        self._generation = 0
        self._player = None

    def _load(self):
        from piper_tts import PiperVoice

        voice = PiperVoice.load(self.model_path)
        list(voice.synthesize("Ready."))
        return voice

    async def warm(self):
        async with self._loading:
            if self.enabled and self._voice is None:
                try:
                    self._voice = await asyncio.to_thread(self._load)
                except Exception:
                    self.enabled = False
                    log.warning("Piper voice unavailable", exc_info=True)

    def _synthesize(self, text):
        return b"".join(chunk.audio_int16_bytes for chunk in self._voice.synthesize(text))

    def _kill(self):
        player, self._player = self._player, None
        if player is not None and player.returncode is None:
            try:
                player.kill()
            except ProcessLookupError:
                pass

    async def stop(self):
        """Invalidate pending synthesis and signal playback without waiting for exit."""
        self._generation += 1
        self._kill()

    async def speak(self, text: str, *, on_speaking=None):
        text = clean_text(text)
        if not self.enabled or not text:
            return
        await self.stop()
        generation = self._generation
        async with self._speaking:
            await self.warm()
            if not self.enabled or generation != self._generation:
                return
            try:
                pcm = await asyncio.to_thread(self._synthesize, text)
            except Exception:
                log.warning("Piper synthesis failed", exc_info=True)
                return
            if not pcm or generation != self._generation:
                return
            try:
                await _notify(on_speaking, True)
                if generation != self._generation:
                    return
                player = await asyncio.create_subprocess_exec(
                    "pw-play", "--raw", "--format=s16", "--channels=1",
                    f"--rate={self._voice.config.sample_rate}", "--latency=10ms", "-",
                    stdin=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.DEVNULL,
                )
                self._player = player
                if generation != self._generation:
                    self._kill()
                else:
                    await player.communicate(pcm)
                    if player.returncode and generation == self._generation:
                        self.enabled = False
                        log.warning("pw-play exited with status %s", player.returncode)
            except OSError:
                self.enabled = False
                log.warning("PipeWire playback unavailable", exc_info=True)
            finally:
                self._kill()
                await _notify(on_speaking, False)
