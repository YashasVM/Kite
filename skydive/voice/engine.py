"""16 kHz mono capture. Controls and feed_audio run on the asyncio loop."""

from __future__ import annotations

import asyncio
import inspect
import logging
import math
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from time import perf_counter

import numpy as np
import onnx_asr
import onnxruntime as ort

from skydive.protocol import HudEvent

RATE = 16_000
FRAME = 512
PRE_ROLL = RATE // 5
MAX_AUDIO = RATE * 30
log = logging.getLogger(__name__)


def _options(threads):
    opts = ort.SessionOptions()
    opts.intra_op_num_threads = threads
    opts.inter_op_num_threads = 1
    for pool in ("intra", "inter"):
        opts.add_session_config_entry(f"session.{pool}_op.allow_spinning", "0")
    return opts


class SileroVad:
    def __init__(self, path=Path.home() / ".local/share/superwhisper/models/vad-v2.onnx"):
        self.session = ort.InferenceSession(str(path), _options(1), providers=["CPUExecutionProvider"])
        self.sr = np.array(RATE, dtype=np.int64)
        self.reset()

    def reset(self):
        self.state = np.zeros((2, 1, 128), np.float32)
        self.context = np.zeros(64, np.float32)

    def prob(self, frame_512: np.ndarray) -> float:
        frame = np.asarray(frame_512, np.float32)
        if frame.shape != (FRAME,):
            raise ValueError("expected 512 mono samples")
        audio = np.concatenate((self.context, frame))[None, :]
        out, self.state = self.session.run(
            ["output", "stateN"], {"input": audio, "state": self.state, "sr": self.sr}
        )
        self.context = frame[-64:].copy()
        return float(out.item())


class ParakeetAsr:
    def __init__(self, path=Path.home() / ".freefall/models/parakeet-tdt-0.6b-v3-int8"):
        self.model = onnx_asr.load_model(
            "nemo-conformer-tdt", path=path, quantization="int8",
            sess_options=_options(6), providers=["CPUExecutionProvider"],
        )

    def warm(self):
        self.transcribe(np.zeros(RATE * 3 // 2, np.float32))

    def transcribe(self, audio_f32: np.ndarray) -> tuple[str, float]:
        start = perf_counter()
        audio = np.ascontiguousarray(audio_f32, dtype=np.float32)
        text = self.model.recognize(audio, sample_rate=RATE)
        return text.strip(), (perf_counter() - start) * 1000


class VoiceEngine:
    """Await start() before capture and stop() on shutdown. Controls are synchronous."""

    def __init__(self, on_transcript, on_hud=None, on_level=None, *,
                 start_mic=True, asr=None, vad=None, on_barge_in=None):
        self.on_barge_in = on_barge_in
        self._tts_active = False
        self.on_transcript = on_transcript
        self.on_hud = on_hud
        self.on_level = on_level
        self.start_mic = start_mic
        self.asr = asr
        self.vad = vad
        self.muted = self.handsfree = False
        self._ready = False
        self._seq = self._last_commit_seq = 0
        self._stream = None
        self._worker = None
        self._ring = np.empty(8 * RATE, np.float32)
        self._pos = self._valid = 0
        self._frame = np.empty(FRAME, np.float32)
        self._filled = self._speech = self._quiet = 0
        self._mode = None
        self._chunks = []
        self._length = 0
        self._generation = 0
        self._spec = None
        self._partial_future = None
        self._partial_text = ""
        self._last_partial = 0.0
        self._tasks = set()
        self._last_level = -float("inf")

    async def start(self, *, start_mic=None):
        if self._worker is not None:
            return
        if start_mic is not None:
            self.start_mic = start_mic
        if self.asr is None:
            self.asr = await asyncio.to_thread(ParakeetAsr)
        if self.vad is None:
            self.vad = await asyncio.to_thread(SileroVad)
        await asyncio.to_thread(self.asr.warm)
        self._worker = ThreadPoolExecutor(max_workers=1, thread_name_prefix="parakeet")
        self._open()
        self._ready = True
        if self.handsfree:
            self._resting_hud()

    def _open(self):
        if self.muted or not self.start_mic or self._worker is None:
            return
        loop = asyncio.get_running_loop()

        def callback(data, frames, timing, status):
            loop.call_soon_threadsafe(deliver, data[:, 0].copy())

        def deliver(samples):
            if self._stream is stream:
                self.feed_audio(samples)

        try:
            import sounddevice as sd
        except (ImportError, OSError):
            log.warning("PortAudio unavailable", exc_info=True)
            return
        try:
            stream = sd.InputStream(samplerate=RATE, channels=1, dtype="float32",
                                    blocksize=160, callback=callback)
            self._stream = stream
            stream.start()
        except (sd.PortAudioError, OSError, RuntimeError, ValueError):
            self._close()
            log.warning("Microphone unavailable", exc_info=True)

    def _close(self):
        stream, self._stream = self._stream, None
        if stream is not None:
            stream.close()

    async def stop(self):
        self._ready = False
        self._close()
        self.cancel()
        if self._worker is not None:
            worker, self._worker = self._worker, None
            await asyncio.to_thread(worker.shutdown, cancel_futures=True)
        if self._tasks:
            await asyncio.gather(*self._tasks, return_exceptions=True)

    @property
    def listening(self):
        return self._mode is not None

    def _track(self, coro):
        task = asyncio.create_task(coro)
        self._tasks.add(task)
        task.add_done_callback(self._tasks.discard)

    def _emit(self, callback, value):
        if callback:
            result = callback(value)
            if inspect.isawaitable(result):
                self._track(result)

    def _append_ring(self, data):
        n = len(data)
        first = min(n, len(self._ring) - self._pos)
        self._ring[self._pos:self._pos + first] = data[:first]
        self._ring[:n - first] = data[first:]
        self._seq += n
        self._pos = (self._pos + n) % len(self._ring)
        self._valid = min(len(self._ring), self._valid + n)

    def _begin(self, mode):
        if self._tts_active:
            # Retain only the two frames that passed the stricter gate.
            self._valid = min(self._valid, 2 * FRAME if mode == "vad" else 0)
        self._mode = mode
        ring_start = self._seq - min(self._valid, PRE_ROLL)
        self._length = self._seq - max(ring_start, self._last_commit_seq)
        self._chunks = [self._ring.take(
            np.arange(self._pos - self._length, self._pos), mode="wrap"
        )]
        self._quiet = 0
        self._last_level = -float("inf")
        self._partial_text = ""
        self._last_partial = perf_counter()
        self._emit(self.on_hud, HudEvent("listening", handsfree=self.handsfree))

        if self._tts_active and self.on_barge_in:
            result = self.on_barge_in()
            if inspect.isawaitable(result):
                self._track(result)

    def _discard_spec(self):
        if self._spec is not None:
            self._spec.cancel()
            self._spec = None

    def _resting_hud(self):
        armed = self._ready and self.handsfree and not self.muted
        self._emit(self.on_hud, HudEvent("listening" if armed else "idle", handsfree=armed))

    def cancel(self):
        self._generation += 1
        self._discard_spec()
        if self._partial_future is not None:
            self._partial_future.cancel()
            self._partial_future = None
        self._mode = None
        self._partial_text = ""
        self._chunks.clear()
        self._valid = self._filled = self._speech = self._quiet = 0
        if self.vad is not None:
            self.vad.reset()
        self._resting_hud()

    def set_muted(self, muted):
        if muted == self.muted:
            return
        self.muted = muted
        if muted:
            self._close()
            self.cancel()
        else:
            self._open()
            if self.handsfree:
                self._resting_hud()

    def set_handsfree(self, enabled):
        if enabled != self.handsfree:
            self.handsfree = enabled
            self.cancel()

    def set_tts_active(self, active: bool):
        if active != self._tts_active:
            self._tts_active = active
            if not self.listening:
                # Keep playback out of the next utterance's pre-roll.
                self._speech = self._valid = self._filled = 0
                if self.vad is not None:
                    self.vad.reset()

    def ptt_down(self):
        if not self._ready or self.muted or self._mode == "ptt":
            return
        if self.listening:
            self.cancel()
        self._begin("ptt")

    def ptt_up(self):
        if self._ready and self._mode == "ptt":
            self._commit()

    def toggle(self):
        if self._mode == "ptt":
            self.ptt_up()
        else:
            self.ptt_down()

    def _infer(self):
        audio = np.concatenate(self._chunks)
        return asyncio.get_running_loop().run_in_executor(
            self._worker, self.asr.transcribe, audio
        )

    def _commit(self):
        self._last_commit_seq = self._seq
        self._mode = None
        self._filled = self._speech = self._quiet = 0
        self.vad.reset()
        if not self._length:
            self._resting_hud()
            return
        future = self._spec if self._spec is not None else self._infer()
        self._spec = None
        if self._partial_future is not None:
            self._partial_future.cancel()
            self._partial_future = None
        partial = self._partial_text
        self._partial_text = ""
        self._chunks.clear()
        self._emit(self.on_hud, HudEvent("thinking", transcript=partial, handsfree=self.handsfree))
        self._track(self._publish(future, self._generation))

    async def _poll_partial(self, future, generation):
        try:
            text, _ = await future
            if generation == self._generation and self.listening and text:
                self._partial_text = text.strip()
                self._emit(
                    self.on_hud,
                    HudEvent("listening", transcript=self._partial_text, level=0.35, handsfree=self.handsfree),
                )
        except Exception:
            pass
        finally:
            if self._partial_future is future:
                self._partial_future = None

    async def _publish(self, future, generation):
        try:
            text, ms = await future
            if generation != self._generation:
                return
            if not self.listening and (self.handsfree or not text):
                self._resting_hud()
            if text:
                await self.on_transcript(text, ms)
        except Exception:
            log.exception("Voice processing failed")
            if generation == self._generation:
                self._emit(self.on_hud, HudEvent("error", handsfree=self.handsfree, summary="Voice processing failed"))

    def _detect(self):
        probability = self.vad.prob(self._frame)
        if not self.listening:
            voiced = probability >= 0.6
            if self._tts_active:
                voiced = probability >= 0.82 and np.mean(self._frame ** 2) >= 0.035 ** 2
            self._speech = self._speech + 1 if voiced else 0
            if self._speech == 2:
                self._begin("vad")
        elif probability >= 0.6:
            self._speech += 1
            self._quiet = 0
            self._discard_spec()
        else:
            self._quiet += 1
            if self._quiet == 3:  # 96 ms
                self._spec = self._infer()
            # Preserve the fast cutoff for sub-160 ms bursts. For real speech,
            # give the user room to pause and think without cutting them off.
            if self._speech * FRAME >= 1.2 * RATE:
                hangover = 30  # 960 ms for deliberate multi-clause speech
            else:
                hangover = 9 if self._speech < 5 else 20  # 288 ms burst, 640 ms normal speech
            if self._quiet >= hangover:
                self._commit()

    def feed_audio(self, samples: np.ndarray):
        """Accept arbitrary chunks, including 10 ms callbacks crossing VAD boundaries."""
        if not self._ready or self.muted:
            return
        samples = np.asarray(samples, np.float32).reshape(-1)
        while samples.size:
            detect = self.handsfree and self._mode != "ptt"
            n = min(samples.size, FRAME - self._filled if detect else len(self._ring))
            if self.listening:
                n = min(n, MAX_AUDIO - self._length)
            chunk, samples = samples[:n], samples[n:]
            self._append_ring(chunk)
            if self.listening:
                self._chunks.append(chunk.copy())
                self._length += n
                now = perf_counter()
                if now - self._last_level >= 1 / 20:
                    self._last_level = now
                    win_n = min(self._valid, 1280)  # 80 ms sliding window for smooth waveform
                    win = self._ring.take(np.arange(self._pos - win_n, self._pos), mode="wrap")
                    rms = float(np.sqrt(np.mean(win ** 2)))
                    peak = float(np.max(np.abs(win)))
                    level = min(1.0, max(0.0, (rms - 0.0025) * 32.0 + peak * 9.0))
                    self._emit(self.on_level, level)
                    self._emit(
                        self.on_hud,
                        HudEvent("listening", transcript=self._partial_text, level=level, handsfree=self.handsfree),
                    )
                if (
                    self._length >= int(0.25 * RATE)
                    and now - self._last_partial >= 0.28
                    and self._partial_future is None
                    and self._spec is None
                    and self._worker is not None
                ):
                    self._last_partial = now
                    self._partial_future = self._infer()
                    self._track(self._poll_partial(self._partial_future, self._generation))
                if self._length == MAX_AUDIO:
                    self._commit()
                    continue
            if detect:
                self._frame[self._filled:self._filled + n] = chunk
                self._filled += n
                if self._filled == FRAME:
                    self._filled = 0
                    self._detect()
