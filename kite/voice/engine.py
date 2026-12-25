"""16 kHz mono capture. Controls and feed_audio run on the asyncio loop."""

from __future__ import annotations

import asyncio
import ctypes
import glob
import inspect
import logging
import math
import os
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from time import perf_counter

import numpy as np
import onnx_asr
import onnxruntime as ort

from kite.protocol import HudAudioEvent, HudEvent

RATE = 16_000
FRAME = 512
PRE_ROLL = RATE // 5
MAX_AUDIO = RATE * 30
# Rescale the one-pole recurrence for a prefix sum. Restart the weights
# every 4096 samples to keep both powers in float64 range on long inputs.
_HP_ALPHA = 0.96
_HP_DECAY = _HP_ALPHA ** np.arange(4096)
_HP_WEIGHTS = (_HP_ALPHA - 1) / _HP_DECAY
FFT_SIZE = 1024
_HANN = np.hanning(FFT_SIZE).astype(np.float32)
_BAND_EDGES_HZ = (80, 160, 260, 420, 680, 1050, 1600, 2500, 3800, 5600)
_BAND_BINS = tuple(
    (
        max(1, int(round(lo * FFT_SIZE / RATE))),
        max(int(round(lo * FFT_SIZE / RATE)) + 1, int(round(hi * FFT_SIZE / RATE))),
    )
    for lo, hi in zip(_BAND_EDGES_HZ, _BAND_EDGES_HZ[1:])
)
NUM_BANDS = len(_BAND_BINS)
log = logging.getLogger(__name__)


_IMPERATIVES = frozenset(
    "open close show hide launch start stop play pause resume mute unmute turn set "
    "switch move go scroll click press type write send copy paste cut undo redo "
    "search find look tell explain summarize read take make create delete run "
    "focus maximize minimize increase decrease raise lower skip cancel".split()
)


_LEADING_FILLERS = frozenset(
    "uh um uhh umm hm hmm ah er okay ok hey yo yeah yep so well great nice cool alright actually just please and no".split()
)
_REQUEST_STARTERS = (
    "can you", "could you", "would you", "will you", "can i", "could i",
    "i want", "i need", "help me", "let s", "lets", "do you", "are you",
    "what is", "whats", "what s", "how do", "where is", "is it", "fix",
)


def is_likely_speaker_bleed(
    transcript: str, *, snr_db: float = 10.0, has_wake: bool = False,
    is_local_cmd: bool = False, origin: str = "vad",
) -> bool:
    """Flag unattended monologues and faint fragments, preserving directed requests."""
    if origin == "ptt" or has_wake or is_local_cmd:
        return False
    words = [w.strip(".,!?\"'") for w in transcript.lower().split()]
    words = [w for w in words if w]
    if not words:
        return False
    # Strip conversational filler prefixes ("uh", "okay", "yeah", "just") before checking intent.
    idx = 0
    while idx < len(words) and words[idx] in _LEADING_FILLERS:
        idx += 1
    trimmed = words[idx:] if idx < len(words) else words
    first = trimmed[0]
    head = " ".join(trimmed[:3])
    if first in _IMPERATIVES or any(head.startswith(p) for p in _REQUEST_STARTERS):
        return False
    return len(words) > 32 or (len(words) <= 5 and snr_db < 4.5)


def _options(threads):
    opts = ort.SessionOptions()
    opts.graph_optimization_level = ort.GraphOptimizationLevel.ORT_ENABLE_ALL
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


DEFAULT_WHISPER_MODEL = "deepdml/faster-whisper-large-v3-turbo-ct2"
DEFAULT_HOTWORDS = (
    "Kite, Skydive, Zen Browser, YouTube, YouTube Music, Alt Tab, Control Tab, Ctrl Tab, "
    "Press Enter, Escape, Backspace, Paste, Copy, workspace, second monitor, fullscreen, "
    "Hyprland, terminal, foot, Chromium, OBS, T3 Code, Spotify, Discord, GitHub, WhatsApp, "
    "Reddit, Claude, ChatGPT, scroll down, scroll up, keep scrolling, mute tab, unmute, "
    "close tab, reopen tab, new tab, next tab, previous tab, volume, brightness, undo"
)
DEFAULT_INITIAL_PROMPT = (
    "Kite desktop voice commands on Linux Hyprland: Alt Tab, Control Tab, Press Enter, "
    "Paste in, Close YouTube Music, Open Zen Browser, switch to workspace 2, "
    "move to second monitor, fullscreen, scroll down, mute tab."
)
_WHISPER_SILENCE_HALLUCINATIONS = frozenset({
    "thank you", "thanks for watching", "thank you for watching",
    "you", "bye", "bye bye", "mbc", "subtitles by", "thanks",
})


def _prepare_asr_audio(audio_f32: np.ndarray, *, pad_ms: int = 160) -> tuple[np.ndarray, float]:
    """Center, gently peak-normalize quiet speech, and pad edges so first/last phonemes aren't clipped."""
    audio = np.ascontiguousarray(audio_f32, dtype=np.float32).reshape(-1)
    if audio.size == 0:
        return audio, 0.0
    audio = audio - float(np.mean(audio))
    rms = float(np.sqrt(np.mean(audio ** 2)))
    peak = float(np.max(np.abs(audio)))
    if 1e-4 < peak < 0.7:
        gain = min(0.85 / peak, 10.0)
        audio = np.clip(audio * gain, -1.0, 1.0).astype(np.float32, copy=False)
    if pad_ms > 0:
        pad = int(RATE * pad_ms / 1000)
        if pad > 0:
            audio = np.pad(audio, (pad, pad), mode="constant")
    return np.ascontiguousarray(audio, dtype=np.float32), rms


def _preload_cuda_libs() -> bool:
    """Preload bundled CUDA 12 cuBLAS shared libraries (nvidia-cublas-cu12) if present."""
    loaded = False
    try:
        import nvidia.cublas.lib as _cublas_lib

        for lib_dir in getattr(_cublas_lib, "__path__", ()):
            for so in sorted(glob.glob(os.path.join(lib_dir, "libcublas*.so.12"))):
                ctypes.CDLL(so, mode=ctypes.RTLD_GLOBAL)
                loaded = True
    except Exception:
        pass
    if not loaded:
        try:
            ctypes.CDLL("libcublas.so.12", mode=ctypes.RTLD_GLOBAL)
            loaded = True
        except OSError:
            pass
    return loaded


def _resolve_whisper_device(
    device: str | None, compute_type: str | None
) -> tuple[str, str]:
    req_dev = (device or os.environ.get("KITE_ASR_DEVICE", "auto")).strip().lower()
    req_ct = (compute_type or os.environ.get("KITE_ASR_COMPUTE_TYPE", "")).strip().lower()
    if req_dev == "auto":
        try:
            import ctranslate2

            if ctranslate2.get_cuda_device_count() > 0 and _preload_cuda_libs():
                return "cuda", req_ct or "int8_float16"
        except Exception:
            pass
        return "cpu", req_ct or "int8"
    if req_dev == "cuda":
        _preload_cuda_libs()
        return "cuda", req_ct or "int8_float16"
    return req_dev, req_ct or "int8"


class FasterWhisperAsr:
    """Local faster-whisper (CTranslate2) backend with desktop hotwords & initial_prompt biasing."""

    def __init__(
        self,
        model_id: str | None = None,
        *,
        device: str | None = None,
        compute_type: str | None = None,
        language: str | None = None,
        cpu_threads: int | None = None,
        hotwords: str | None = None,
        initial_prompt: str | None = None,
    ):
        from faster_whisper import WhisperModel

        self.model_id = model_id or os.environ.get("KITE_WHISPER_MODEL", DEFAULT_WHISPER_MODEL)
        self.device, self.compute_type = _resolve_whisper_device(device, compute_type)
        lang_env = os.environ.get("KITE_ASR_LANGUAGE", "en") if language is None else language
        self.language = None if not lang_env or lang_env.strip().lower() == "auto" else lang_env.strip()
        self.cpu_threads = cpu_threads if cpu_threads is not None else int(os.environ.get("KITE_ASR_THREADS", "6"))
        self.hotwords = DEFAULT_HOTWORDS if hotwords is None else hotwords
        self.initial_prompt = DEFAULT_INITIAL_PROMPT if initial_prompt is None else initial_prompt
        # Keep ASR queue uncontended so final commit runs immediately (~250 ms on CUDA).
        self.supports_fast_partials = False
        def _load(dev: str, ct: str):
            try:
                return WhisperModel(
                    self.model_id,
                    device=dev,
                    compute_type=ct,
                    cpu_threads=self.cpu_threads,
                    local_files_only=True,
                )
            except Exception:
                return WhisperModel(
                    self.model_id,
                    device=dev,
                    compute_type=ct,
                    cpu_threads=self.cpu_threads,
                )

        try:
            self.model = _load(self.device, self.compute_type)
        except Exception:
            if self.device != "cuda":
                raise
            log.warning("CUDA FasterWhisperAsr failed, retrying on CPU INT8", exc_info=True)
            self.device, self.compute_type = "cpu", "int8"
            self.model = _load(self.device, self.compute_type)
        log.info(
            "Loaded FasterWhisperAsr model=%s device=%s compute=%s lang=%s",
            self.model_id, self.device, self.compute_type, self.language or "auto",
        )

    def warm(self):
        # Run one real forward pass through CTranslate2 so the first spoken command has no cold penalty.
        segs, _ = self.model.transcribe(
            np.zeros(RATE, dtype=np.float32),
            language=self.language,
            beam_size=1,
            best_of=1,
            temperature=0.0,
            without_timestamps=True,
            condition_on_previous_text=False,
            vad_filter=False,
        )
        list(segs)

    def transcribe(self, audio_f32: np.ndarray) -> tuple[str, float]:
        start = perf_counter()
        audio, rms = _prepare_asr_audio(audio_f32, pad_ms=160)
        if audio.size == 0 or rms < 1e-4:
            return "", (perf_counter() - start) * 1000
        segments, _info = self.model.transcribe(
            audio,
            language=self.language,
            beam_size=1,
            best_of=1,
            temperature=0.0,
            without_timestamps=True,
            condition_on_previous_text=False,
            vad_filter=False,
            no_speech_threshold=0.6,
            initial_prompt=self.initial_prompt or None,
            hotwords=self.hotwords or None,
        )
        parts: list[str] = []
        for seg in segments:
            nsp = getattr(seg, "no_speech_prob", 0.0)
            alp = getattr(seg, "avg_logprob", 0.0)
            chunk = seg.text.strip()
            if not chunk:
                continue
            if nsp > 0.78 and alp < -0.75:
                continue
            if alp < -0.8 and chunk.lower().strip(" .,!?") in _WHISPER_SILENCE_HALLUCINATIONS:
                continue
            parts.append(chunk)
        text = " ".join(parts).strip()
        if text and rms < 0.008 and text.lower().strip(" .,!?") in _WHISPER_SILENCE_HALLUCINATIONS:
            text = ""
        return text, (perf_counter() - start) * 1000


class ParakeetAsr:
    def __init__(self, path=Path.home() / ".local/share/kite/models/parakeet-tdt-0.6b-v3-int8"):
        providers = ["CPUExecutionProvider"]
        if "CUDAExecutionProvider" in ort.get_available_providers():
            providers.insert(0, "CUDAExecutionProvider")
        self.model = onnx_asr.load_model(
            "nemo-conformer-tdt", path=path, quantization="int8",
            sess_options=_options(6), providers=providers,
        )

    def warm(self):
        self.transcribe(np.zeros(RATE * 3 // 2, np.float32))

    def transcribe(self, audio_f32: np.ndarray) -> tuple[str, float]:
        start = perf_counter()
        audio = np.ascontiguousarray(audio_f32, dtype=np.float32)
        text = self.model.recognize(audio, sample_rate=RATE)
        return text.strip(), (perf_counter() - start) * 1000


def default_asr():
    backend = os.environ.get("KITE_ASR_BACKEND", "faster-whisper").strip().lower()
    if backend in ("parakeet", "onnx", "onnx-asr"):
        return ParakeetAsr()
    try:
        return FasterWhisperAsr()
    except Exception:
        log.warning("FasterWhisperAsr unavailable, falling back to ParakeetAsr", exc_info=True)
        return ParakeetAsr()


class VoiceEngine:
    """Await start() before capture and stop() on shutdown. Controls are synchronous."""

    def __init__(self, on_transcript, on_hud=None, on_level=None, *,
                 start_mic=True, asr=None, vad=None, on_barge_in=None,
                 on_audio=None, on_partial=None,
                 fast_commit_check: Callable[[str], bool] | None = None):
        self.fast_commit_check = fast_commit_check
        self.on_barge_in = on_barge_in
        self._tts_active = False
        self.on_transcript = on_transcript
        self.on_hud = on_hud
        self.on_level = on_level
        self.on_audio = on_audio
        self.on_partial = on_partial
        self.start_mic = start_mic
        self.asr = asr
        self.vad = vad
        self.muted = self.handsfree = False
        self._ready = False
        self._seq = self._last_commit_seq = 0
        self._stream = None
        self._worker = None
        self._partial_worker = None
        self._ring = np.empty(8 * RATE, np.float32)
        self._pos = self._valid = 0
        self._frame = np.empty(FRAME, np.float32)
        self._filled = self._speech = self._quiet = 0
        self._mode = None
        self._capture_id = 0
        self._chunks = []
        self._length = 0
        self._generation = 0
        self._spec = None
        self._partial_future = None
        self._partial_text = ""
        self._last_partial = 0.0
        self._tasks = set()
        self._last_level = -float("inf")
        self._smooth_level = 0.0
        self._smooth_bands = [0.0] * NUM_BANDS
        self._noise_rms = 0.0035
        self._speech_power = 0.0
        self._last_utterance_snr_db = 0.0
        self._hp_prev_x = 0.0
        self._hp_prev_y = 0.0

    async def start(self, *, start_mic=None):
        if self._worker is not None:
            return
        if start_mic is not None:
            self.start_mic = start_mic
        if self.asr is None:
            self.asr = await asyncio.to_thread(default_asr)
        if self.vad is None:
            self.vad = await asyncio.to_thread(SileroVad)
        await asyncio.to_thread(self.asr.warm)
        self._worker = ThreadPoolExecutor(max_workers=1, thread_name_prefix="parakeet")
        # A running partial cannot be cancelled. Keep it off the final ASR queue.
        self._partial_worker = ThreadPoolExecutor(max_workers=1, thread_name_prefix="partial")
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
                self.feed_audio(self._highpass(samples))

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
        if self._partial_worker is not None:
            worker, self._partial_worker = self._partial_worker, None
            await asyncio.to_thread(worker.shutdown, cancel_futures=True)
        if self._tasks:
            await asyncio.gather(*self._tasks, return_exceptions=True)

    @property
    def last_utterance_snr_db(self) -> float:
        """Speech level relative to the pre-capture room noise floor."""
        return self._last_utterance_snr_db

    @property
    def listening(self):
        return self._mode is not None

    @property
    def ready(self):
        return self._ready

    @property
    def mic_available(self):
        return self._stream is not None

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
        self._capture_id += 1
        ring_start = self._seq - min(self._valid, PRE_ROLL)
        self._length = self._seq - max(ring_start, self._last_commit_seq)
        self._chunks = [self._ring.take(
            np.arange(self._pos - self._length, self._pos), mode="wrap"
        )]
        self._quiet = 0
        self._last_level = -float("inf")
        self._smooth_level = 0.0
        self._smooth_bands = [0.0] * NUM_BANDS
        if mode != "vad":
            self._speech_power = 0.0
            self._speech = 0
        self._partial_text = ""
        self._last_partial = perf_counter()
        self._emit(
            self.on_hud,
            HudEvent("listening", handsfree=self.handsfree, capture_id=self._capture_id),
        )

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

    def toggle_once(self):
        """Click-to-speak: starts listening with auto-endpointing on silence; second click commits immediately."""
        if not self._ready or self.muted:
            return
        if self._mode in ("once", "ptt"):
            self._commit()
            return
        if self.listening:
            self.cancel()
        self._begin("once")

    def _infer(self, *, partial=False):
        audio = np.concatenate(self._chunks)
        return asyncio.get_running_loop().run_in_executor(
            self._partial_worker if partial else self._worker, self.asr.transcribe, audio
        )

    def _commit(self):
        self._last_commit_seq = self._seq
        origin = "ptt" if self._mode in ("ptt", "once") else (self._mode or "vad")
        capture_id = self._capture_id
        if self._mode == "ptt":
            # Manual capture skips VAD, so use energy across the entire recording.
            power = sum(float(np.dot(c, c)) for c in self._chunks) / max(1, self._length)
        else:
            power = self._speech_power / max(1, self._speech)
        snr_db = 10 * math.log10(max(power, 1e-12) / self._noise_rms**2)
        self._mode = None
        self._filled = self._speech = self._quiet = 0
        self.vad.reset()
        if not self._length:
            self._resting_hud()
            return
        self._last_utterance_snr_db = snr_db
        future = self._spec if self._spec is not None else self._infer()
        self._spec = None
        if self._partial_future is not None:
            self._partial_future.cancel()
            self._partial_future = None
        partial = self._partial_text
        self._partial_text = ""
        self._chunks.clear()
        self._emit(
            self.on_hud,
            HudEvent("thinking", transcript=partial, handsfree=self.handsfree, capture_id=capture_id),
        )
        self._track(self._publish(future, self._generation, origin, capture_id, snr_db))

    def _analyze_audio(self) -> tuple[float, tuple[float, ...]]:
        """Compute perceptual dB level and 9-band FFT voice spectrum from the ring buffer."""
        win_n = min(self._valid, FFT_SIZE)
        if win_n <= 0:
            self._smooth_level = 0.0
            self._smooth_bands = [0.0] * NUM_BANDS
            return 0.0, tuple(self._smooth_bands)

        win = self._ring.take(np.arange(self._pos - win_n, self._pos), mode="wrap")
        rms = float(np.sqrt(np.mean(win ** 2)))
        db = 20.0 * math.log10(max(rms, 1e-6))
        raw_level = min(1.0, max(0.0, (db + 50.0) / 40.0))
        alpha = 0.73 if raw_level > self._smooth_level else 0.26
        self._smooth_level = self._smooth_level * (1.0 - alpha) + raw_level * alpha

        if win_n < FFT_SIZE:
            padded = np.zeros(FFT_SIZE, dtype=np.float32)
            padded[-win_n:] = win
        else:
            padded = win
        # Remove DC offset before windowing so the lowest voice band stays accurate
        centered = padded - float(np.mean(padded))
        spec = np.abs(np.fft.rfft(centered * _HANN)) / (FFT_SIZE * 0.5)

        out_bands: list[float] = []
        for idx, (lo, hi) in enumerate(_BAND_BINS):
            slice_mag = spec[lo:hi]
            # Blend RMS and peak in the band so vocal formants stand out cleanly
            band_rms = float(np.sqrt(np.mean(slice_mag ** 2)))
            band_peak = float(np.max(slice_mag))
            mag = 0.6 * band_rms + 0.4 * band_peak
            band_db = 20.0 * math.log10(max(mag, 1e-6))
            raw_band = min(1.0, max(0.0, (band_db + 68.0) / 44.0))
            prev = self._smooth_bands[idx]
            b_alpha = 0.73 if raw_band > prev else 0.26
            val = prev * (1.0 - b_alpha) + raw_band * b_alpha
            self._smooth_bands[idx] = val
            out_bands.append(round(val, 3))

        return round(self._smooth_level, 3), tuple(out_bands)

    async def _poll_partial(self, future, generation, capture_id):
        try:
            text, _ = await future
            if generation == self._generation and self.listening and capture_id == self._capture_id and text:
                self._partial_text = text.strip()
                if self.on_partial is not None:
                    self._emit(self.on_partial, (self._partial_text, capture_id))
                else:
                    self._emit(
                        self.on_hud,
                        HudEvent(
                            "listening",
                            transcript=self._partial_text,
                            level=round(self._smooth_level, 3),
                            bands=tuple(round(b, 3) for b in self._smooth_bands),
                            handsfree=self.handsfree,
                            capture_id=capture_id,
                        ),
                    )
        except Exception:
            pass
        finally:
            if self._partial_future is future:
                self._partial_future = None

    async def _publish(self, future, generation, origin, capture_id, snr_db):
        try:
            text, ms = await future
            if generation != self._generation:
                return
            if not self.listening and not text:
                self._resting_hud()
            if text:
                # Another capture may have committed while inference was running.
                self._last_utterance_snr_db = snr_db
                sig = inspect.signature(self.on_transcript)
                if "origin" in sig.parameters:
                    await self.on_transcript(text, ms, origin=origin)
                else:
                    await self.on_transcript(text, ms)
                if not self.listening and self.handsfree and self.on_audio is None:
                    self._resting_hud()
        except Exception:
            log.exception("Voice processing failed")
            if generation == self._generation:
                self._emit(self.on_hud, HudEvent("error", handsfree=self.handsfree, summary="Voice processing failed"))

    def _highpass(self, samples: np.ndarray) -> np.ndarray:
        """1-pole ~100 Hz high-pass filter to strip laptop fan hum & desk rumble from live mic."""
        if samples.size == 0:
            return samples
        if samples.size > _HP_DECAY.size:
            n = _HP_DECAY.size
            return np.concatenate([self._highpass(samples[i:i+n]) for i in range(0, samples.size, n)])

        # For z = y - x, z[n] = alpha*z[n-1] + (alpha-1)*x[n].
        # Divide by alpha**n to turn the recurrence into a cumulative sum.
        z = samples * _HP_WEIGHTS[:samples.size]
        z[0] += _HP_ALPHA * (self._hp_prev_y - self._hp_prev_x)
        np.add.accumulate(z, out=z)
        z *= _HP_DECAY[:samples.size]
        z += samples
        self._hp_prev_x = float(samples[-1])
        self._hp_prev_y = float(z[-1])
        return z.astype(np.float32)

    def _maybe_fast_commit(self, spec):
        # A new capture, cancellation or resumed speech always detaches this future.
        if (spec is not self._spec or not self.listening or self._quiet < 7
                or spec.cancelled() or spec.exception() is not None):
            return
        text, _ = spec.result()
        try:
            complete = text and self.fast_commit_check(text)
        except Exception:
            log.exception("Fast command check failed")
            return
        if complete and spec is self._spec and self.listening and self._quiet >= 7:
            self._commit()

    def _endpoint(self, hangover):
        if self._quiet == 3:  # 96 ms
            self._spec = self._infer()
        elif self._quiet == 7 and self.fast_commit_check is not None and self._spec is not None:
            if self._spec.done():
                self._maybe_fast_commit(self._spec)
            else:
                self._spec.add_done_callback(self._maybe_fast_commit)
        elif self._quiet >= hangover:
            self._commit()

    def _detect(self):
        probability = self.vad.prob(self._frame)
        frame_rms = float(np.sqrt(np.mean(self._frame ** 2)))
        # Track ambient room noise floor during non-speech so distant chatter/fan hum is rejected.
        if not self.listening and probability < 0.35:
            self._noise_rms = 0.95 * self._noise_rms + 0.05 * min(frame_rms, 0.035)
            self._noise_rms = max(0.002, min(0.035, self._noise_rms))

        near_field_start = max(0.0095, self._noise_rms * 2.8)
        near_field_hold = max(0.005, self._noise_rms * 1.5)

        if not self.listening:
            voiced = probability >= 0.6 and frame_rms >= near_field_start
            if self._tts_active:
                voiced = probability >= 0.82 and frame_rms >= 0.035
            if not self._speech:
                self._speech_power = 0.0
            if voiced:
                self._speech_power += frame_rms**2
            self._speech = self._speech + 1 if voiced else 0
            if self._speech == 2:
                self._begin("vad")
            return

        once = self._mode == "once"
        if probability >= (0.45 if once else 0.48) and frame_rms >= near_field_hold:
            self._speech += 1
            self._speech_power += frame_rms**2
            self._quiet = 0
            self._discard_spec()
            return

        self._quiet += 1
        if not self._speech:
            if self._quiet >= 188:  # ~6s of silence after clicking
                self.cancel()
            return
        if self._speech * FRAME >= 1.2 * RATE:
            hangover = 21 if once else 30
        elif self._speech < 4:
            hangover = 9
        else:
            hangover = 13 if once else 20
        self._endpoint(hangover)

    def feed_audio(self, samples: np.ndarray):
        """Accept arbitrary chunks, including 10 ms callbacks crossing VAD boundaries."""
        if not self._ready or self.muted:
            return
        samples = np.asarray(samples, np.float32).reshape(-1)
        while samples.size:
            detect = (self.handsfree and self._mode != "ptt") or self._mode == "once"
            n = min(samples.size, FRAME - self._filled if detect else len(self._ring))
            if self.listening:
                n = min(n, MAX_AUDIO - self._length)
            chunk, samples = samples[:n], samples[n:]
            self._append_ring(chunk)
            now = perf_counter()
            if self.listening:
                self._chunks.append(chunk.copy())
                self._length += n
                if now - self._last_level >= 1 / 30:
                    self._last_level = now
                    level, bands = self._analyze_audio()
                    self._emit(self.on_level, level)
                    if self.on_audio is not None:
                        self._emit(
                            self.on_audio,
                            HudAudioEvent(
                                capture_id=self._capture_id,
                                level=level,
                                bands=bands,
                            ),
                        )
                    else:
                        self._emit(
                            self.on_hud,
                            HudEvent(
                                "listening",
                                transcript=self._partial_text,
                                level=level,
                                bands=bands,
                                handsfree=self.handsfree,
                                capture_id=self._capture_id,
                            ),
                        )
                if (
                    getattr(self.asr, "supports_fast_partials", True)
                    and self._length >= int(0.45 * RATE)
                    and now - self._last_partial >= 0.55
                    and self._quiet == 0
                    and self._partial_future is None
                    and self._spec is None
                    and self._partial_worker is not None
                ):
                    self._last_partial = now
                    self._partial_future = self._infer(partial=True)
                    self._track(self._poll_partial(self._partial_future, self._generation, self._capture_id))
                if self._length == MAX_AUDIO:
                    self._commit()
                    continue
            if detect:
                self._frame[self._filled:self._filled + n] = chunk
                self._filled += n
                if self._filled == FRAME:
                    self._filled = 0
                    self._detect()
