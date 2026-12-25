import asyncio
import threading
from timeit import repeat
from unittest.mock import AsyncMock, Mock

import numpy as np
import pytest

from kite.voice import engine as voice
from kite.voice.earcons import EarconPlayer
from kite.voice.engine import FRAME, RATE, VoiceEngine, is_likely_speaker_bleed


def _reference(samples):
    output = np.empty_like(samples, dtype=np.float32)
    px = py = 0.0
    for i in range(samples.size):
        x = float(samples[i])
        y = 0.96 * (py + x - px)
        output[i] = y
        px, py = x, y
    return output


def test_highpass_stream_continuity():
    engine = VoiceEngine(None)
    samples = np.random.default_rng(12).uniform(-1, 1, 2 * RATE).astype(np.float32)
    blocks = np.split(samples, [0, 1, 161, 673, 675, 4771, 16000])
    actual = np.concatenate([engine._highpass(block) for block in blocks])
    expected = _reference(samples)
    assert actual.dtype == np.float32
    np.testing.assert_allclose(actual, expected, atol=1e-5, rtol=0)
    assert engine._hp_prev_x == samples[-1]
    assert engine._hp_prev_y == pytest.approx(expected[-1], abs=1e-6)


def test_highpass_speed():
    engine = VoiceEngine(None)
    samples = np.random.default_rng(7).standard_normal(RATE, dtype=np.float32)
    # Use best times over several batches to reduce scheduling noise.
    original = min(repeat(lambda: _reference(samples), number=4, repeat=5))
    vectorized = min(repeat(lambda: engine._highpass(samples), number=4, repeat=5))
    assert original / vectorized > 10


@pytest.mark.parametrize("cuda", [True, False])
def test_asr_providers(monkeypatch, cuda):
    providers = ["CPUExecutionProvider"]
    if cuda:
        providers.insert(0, "CUDAExecutionProvider")
    monkeypatch.setattr(voice.ort, "get_available_providers", lambda: providers)
    load = Mock()
    monkeypatch.setattr(voice.onnx_asr, "load_model", load)
    voice.ParakeetAsr()
    options = load.call_args.kwargs
    assert options["providers"] == providers
    assert options["sess_options"].graph_optimization_level == voice.ort.GraphOptimizationLevel.ORT_ENABLE_ALL


async def _engine(text="open terminal", *, once=False):
    asr = Mock()
    asr.transcribe.return_value = (text, 35.0)
    vad = Mock()
    vad.prob.side_effect = lambda frame: float(frame.mean() > 0.01)
    engine = VoiceEngine(
        AsyncMock(), asr=asr, vad=vad, start_mic=False,
        fast_commit_check=Mock(side_effect=lambda s: s == "open terminal"),
    )
    await engine.start()
    if once:
        engine.toggle_once()
    else:
        engine.set_handsfree(True)
    return engine


@pytest.mark.parametrize("once,speech,hangover", [
    (False, 10, 20), (False, 38, 30), (True, 10, 13), (True, 38, 21),
])
@pytest.mark.parametrize("complete", [True, False])
def test_speculative_endpoint(once, speech, hangover, complete):
    async def run():
        text = "open terminal" if complete else "open the"
        engine = await _engine(text, once=once)
        try:
            engine.feed_audio(np.full(FRAME * speech, 0.035))
            engine.feed_audio(np.zeros(FRAME * 3))
            await asyncio.wait_for(engine._spec, 2)
            engine.feed_audio(np.zeros(FRAME * 3))
            assert engine.listening
            engine.fast_commit_check.assert_not_called()
            engine.feed_audio(np.zeros(FRAME))
            if not complete:
                engine.feed_audio(np.zeros(FRAME * (hangover - 8)))
                assert engine.listening
                engine.feed_audio(np.zeros(FRAME))
            assert not engine.listening
            await asyncio.gather(*engine._tasks)
            engine.fast_commit_check.assert_called_once_with(text)
            engine.asr.transcribe.assert_called_once()
            engine.on_transcript.assert_awaited_once_with(text, 35.0)
            assert engine.last_utterance_snr_db == pytest.approx(20.0, abs=1e-4)
        finally:
            await engine.stop()

    asyncio.run(run())


@pytest.mark.parametrize("interruption", [None, "resume", "cancel"])
def test_late_speculation(interruption):
    async def run():
        engine = await _engine()
        try:
            spec = asyncio.get_running_loop().create_future()
            engine._infer = Mock(return_value=spec)
            engine.feed_audio(np.ones(FRAME * 10))
            engine.feed_audio(np.zeros(FRAME * 7))
            assert engine.listening
            spec.set_result(("open terminal", 150.0))
            # Change the capture before the queued done callback executes.
            if interruption == "resume":
                engine.feed_audio(np.ones(FRAME))
            elif interruption == "cancel":
                engine.cancel()
                engine.feed_audio(np.ones(FRAME * 2))
            await asyncio.sleep(0)
            if interruption:
                assert engine.listening
                engine.fast_commit_check.assert_not_called()
                engine.on_transcript.assert_not_awaited()
            else:
                assert not engine.listening
                await asyncio.gather(*engine._tasks)
                engine.on_transcript.assert_awaited_once_with("open terminal", 150.0)
        finally:
            await engine.stop()

    asyncio.run(run())


def test_blocked_partial_does_not_delay_endpoint():
    async def run():
        engine = await _engine()
        started, release = threading.Event(), threading.Event()

        def transcribe(audio):
            if not started.is_set():
                started.set()
                assert release.wait(5)
                return "open", 500.0
            return "open terminal", 50.0

        engine.asr.transcribe.side_effect = transcribe
        try:
            engine.feed_audio(np.ones(FRAME * 16))
            engine._last_partial -= 1
            engine.feed_audio(np.ones(FRAME))
            assert await asyncio.to_thread(started.wait, 2)
            engine.feed_audio(np.zeros(FRAME * 3))
            await asyncio.wait_for(engine._spec, 2)
            engine.feed_audio(np.zeros(FRAME * 4))
            assert not engine.listening
            await asyncio.wait_for(asyncio.gather(*engine._tasks, return_exceptions=True), 2)
            engine.on_transcript.assert_awaited_once_with("open terminal", 50.0)
        finally:
            release.set()
            await engine.stop()

    asyncio.run(run())


def test_bleed_exemptions_and_thresholds():
    monologue = "Welcome back to the channel, today we will be reviewing these products. " * 4
    assert is_likely_speaker_bleed(monologue)
    assert not is_likely_speaker_bleed(monologue, origin="ptt")
    assert not is_likely_speaker_bleed(monologue, has_wake=True)
    assert not is_likely_speaker_bleed(monologue, is_local_cmd=True)
    assert not is_likely_speaker_bleed("Summarize " + monologue)
    assert is_likely_speaker_bleed("and then", snr_db=4.49)
    assert not is_likely_speaker_bleed("and then", snr_db=4.5)
    assert not is_likely_speaker_bleed("Open terminal", snr_db=2)


def test_earcon_pcm():
    player = EarconPlayer()
    durations = {"arm": 40, "local_ok": 24, "done": 55, "undo": 42, "error": 45, "cruise": 18}
    for name, ms in durations.items():
        samples = np.frombuffer(player._pcm[name], dtype="<i2")
        assert samples.size == 48 * ms
        assert samples[0] == samples[-1] == 0
        assert 4000 < np.abs(samples.astype(int)).max() <= 32767 * 10 ** (-18 / 20)


def test_earcons_disabled_or_missing(monkeypatch):
    player = EarconPlayer(enabled=False)
    spawn = AsyncMock()
    callback = Mock()
    monkeypatch.setattr(asyncio, "create_subprocess_exec", spawn)
    monkeypatch.setattr("shutil.which", lambda _: "pw-play")
    asyncio.run(player.play("arm", on_playing=callback))
    player.enabled = True
    monkeypatch.setattr("shutil.which", lambda _: None)
    asyncio.run(player.play("arm", on_playing=callback))
    spawn.assert_not_called()
    callback.assert_not_called()


def test_earcon_debounce_and_gate(monkeypatch):
    async def run():
        player = EarconPlayer()
        states = []
        release = asyncio.Event()
        started = asyncio.Event()

        async def communicate(pcm):
            started.set()
            await release.wait()

        process = Mock(returncode=0, communicate=AsyncMock(side_effect=communicate))
        spawn = AsyncMock(return_value=process)
        monkeypatch.setattr("shutil.which", lambda _: "pw-play")
        monkeypatch.setattr(asyncio, "create_subprocess_exec", spawn)
        await asyncio.wait_for(player.play("arm", on_playing=states.append), 0.5)
        await asyncio.wait_for(started.wait(), 1)
        assert states == [True]
        for _ in range(5):
            await player.play("local_ok", on_playing=states.append)
        release.set()
        await player._task
        spawn.assert_awaited_once()
        process.communicate.assert_awaited_once_with(player._pcm["arm"])
        assert states == [True, False]

    asyncio.run(run())


def test_prepare_asr_audio_normalizes_and_pads():
    quiet = np.full(RATE // 2, 0.02, dtype=np.float32) * np.sin(np.linspace(0, 40, RATE // 2, dtype=np.float32))
    out, rms = voice._prepare_asr_audio(quiet, pad_ms=160)
    assert rms > 0.005
    assert out.size == quiet.size + 2 * int(RATE * 0.16)
    assert np.max(np.abs(out)) == pytest.approx(0.2, abs=0.05)  # 10x cap on peak ~0.02 -> ~0.2
    assert np.all(out[:100] == 0.0) and np.all(out[-100:] == 0.0)


def test_faster_whisper_asr_hotwords_and_hallucination_filter(monkeypatch):
    class FakeSeg:
        def __init__(self, text, no_speech_prob=0.1, avg_logprob=-0.2):
            self.text = text
            self.no_speech_prob = no_speech_prob
            self.avg_logprob = avg_logprob

    calls = []

    class FakeModel:
        def __init__(self, model_id, **kwargs):
            self.init = (model_id, kwargs)

        def transcribe(self, audio, **kwargs):
            calls.append(kwargs)
            if kwargs.get("hotwords"):
                return [FakeSeg("Alt Tab")], None
            return [FakeSeg("Thank you.")], None

    monkeypatch.setattr("faster_whisper.WhisperModel", FakeModel)
    asr = voice.FasterWhisperAsr(device="cpu", compute_type="int8")
    assert asr.supports_fast_partials is False

    # Pure silence skips inference
    text, _ = asr.transcribe(np.zeros(RATE, dtype=np.float32))
    assert text == "" and not calls

    # Real speech passes hotwords + initial_prompt + language='en'
    speech = (0.05 * np.sin(np.linspace(0, 100, RATE, dtype=np.float32))).astype(np.float32)
    text, ms = asr.transcribe(speech)
    assert text == "Alt Tab" and ms >= 0
    assert calls[0]["language"] == "en"
    assert "Alt Tab" in calls[0]["hotwords"]
    assert "Press Enter" in calls[0]["initial_prompt"]

    # Faint silence hallucination is stripped
    asr.hotwords = ""
    faint = (0.003 * np.sin(np.linspace(0, 100, RATE, dtype=np.float32))).astype(np.float32)
    text2, _ = asr.transcribe(faint)
    assert text2 == ""
