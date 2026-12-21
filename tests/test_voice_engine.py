import asyncio
import threading
from unittest.mock import AsyncMock, Mock

import numpy as np
import sounddevice as sd

from skydive.voice.engine import FRAME, MAX_AUDIO, PRE_ROLL, RATE, ParakeetAsr, SileroVad, VoiceEngine


def test_silero():
    vad = SileroVad()
    assert vad.prob(np.zeros(FRAME)) < 0.2
    t = np.arange(FRAME * 20) / RATE
    phase = 2 * np.pi * (130 * t + 25 * t**2)
    signal = (0.2 * np.sin(phase) + 0.1 * np.sin(4 * phase) +
              0.07 * np.sin(11 * phase)) * np.sin(4 * np.pi * t)**2
    frames = signal.astype(np.float32).reshape(-1, FRAME)
    vad.reset()
    first = [vad.prob(frame) for frame in frames]
    assert all(0 <= p <= 1 for p in first)
    assert np.any(vad.state)
    np.testing.assert_array_equal(vad.context, frames[-1, -64:])
    continued = vad.prob(frames[0])
    vad.reset()
    assert not vad.state.any() and not vad.context.any()
    assert continued != first[0]
    np.testing.assert_allclose([vad.prob(frame) for frame in frames], first)


def test_parakeet():
    model = ParakeetAsr()
    model.warm()
    audio = np.zeros(24000, np.float32)
    timings = []
    for _ in range(3):
        text, ms = model.transcribe(audio)
        assert isinstance(text, str)
        timings.append(ms)
    print("Warm 1.5 s ASR (ms)", timings)
    assert 0 < np.median(timings) < 150


class FakeAsr:
    def __init__(self):
        self.calls = []
        self.started = threading.Event()
        self.release = threading.Event()
        self.release.set()

    def warm(self):
        pass

    def transcribe(self, audio):
        self.calls.append(audio)
        self.started.set()
        assert self.release.wait(3)
        return f"result {len(self.calls)}", 42.0


async def setup_engine(**kwargs):
    vad = Mock()
    vad.prob.side_effect = lambda frame: float(frame.mean())
    engine = VoiceEngine(AsyncMock(), asr=FakeAsr(), vad=vad, start_mic=False, **kwargs)
    await engine.start()
    return engine


async def drain(engine):
    await asyncio.wait_for(asyncio.gather(*engine._tasks), 3)


def test_cold_start_ptt():
    engine = VoiceEngine(AsyncMock(), start_mic=False)
    engine.ptt_down()
    assert not engine.listening
    engine.ptt_up()
    engine.toggle()
    assert not engine.listening


def test_rapid_ptt_does_not_replay():
    async def run():
        engine = await setup_engine()
        engine.ptt_down()
        engine.feed_audio(np.ones(8 * RATE + 160))
        engine.ptt_up()
        engine.ptt_down()
        engine.ptt_up()
        await drain(engine)
        assert len(engine.asr.calls) == 1
        fresh = np.full(160, 0.25, np.float32)
        engine.feed_audio(fresh)
        engine.ptt_down()
        engine.ptt_up()
        await drain(engine)
        np.testing.assert_array_equal(engine.asr.calls[1], fresh)
        await engine.stop()
    asyncio.run(run())


def test_ptt():
    async def run():
        levels, hud = [], []
        engine = await setup_engine(on_level=levels.append, on_hud=hud.append)
        history = np.linspace(-1, 1, 8 * RATE + 160, dtype=np.float32)
        engine.feed_audio(history)
        engine.ptt_down()
        engine.ptt_down()
        audio = np.full(1600, 0.25, np.float32)
        for block in audio.reshape(-1, 160):
            engine.feed_audio(block)
        engine.ptt_up()
        engine.ptt_up()
        await drain(engine)
        np.testing.assert_array_equal(engine.asr.calls[0], np.r_[history[-PRE_ROLL:], audio])
        engine.on_transcript.assert_awaited_once_with("result 1", 42.0)
        assert len(levels) == 1 and levels[0] > 0.5 and hud[-2].level == levels[0]
        assert hud[-1].state == "thinking"
        engine.toggle()
        engine.feed_audio(np.ones(MAX_AUDIO))
        assert not engine.listening
        await drain(engine)
        assert engine.asr.calls[-1].size == MAX_AUDIO
        await engine.stop()
    asyncio.run(run())


def test_cancel_and_mute():
    async def run():
        engine = await setup_engine()
        engine.asr.release.clear()
        engine.toggle()
        engine.feed_audio(np.ones(160))
        engine.toggle()
        assert await asyncio.to_thread(engine.asr.started.wait, 2)
        engine.cancel()
        engine.asr.release.set()
        await drain(engine)
        engine.on_transcript.assert_not_awaited()
        engine.set_muted(True)
        engine.ptt_down()
        engine.feed_audio(np.ones(160))
        assert not engine.listening
        engine.set_muted(False)
        engine.ptt_down()
        engine.feed_audio(np.zeros(160))
        engine.ptt_up()
        await drain(engine)
        assert engine.asr.calls[-1].size == 160
        await engine.stop()
    asyncio.run(run())


def test_handsfree():
    async def run():
        hud = []
        engine = await setup_engine(on_hud=hud.append)
        engine.set_handsfree(True)
        assert hud[-1].state == "listening" and hud[-1].handsfree

        def feed(*values):
            data = np.repeat(np.array(values, np.float32), FRAME)
            for i in range(0, len(data), 160):
                engine.feed_audio(data[i:i + 160])

        feed(1, 0, 0.6)
        assert not engine.listening
        feed(1)
        assert engine.listening
        feed(0, 0)
        assert not engine.asr.calls
        feed(0)
        assert await asyncio.to_thread(engine.asr.started.wait, 2)
        engine.on_transcript.assert_not_awaited()
        feed(1, *([0] * 8))
        assert engine.listening
        engine.on_transcript.assert_not_awaited()
        feed(0)
        assert not engine.listening
        await drain(engine)
        engine.on_transcript.assert_awaited_once_with("result 2", 42.0)
        assert [len(x) for x in engine.asr.calls] == [7 * FRAME, 11 * FRAME]
        assert hud[-1].state == "listening" and hud[-1].handsfree
        assert all(event.state != "idle" for event in hud)
        engine.set_handsfree(False)
        feed(1, 1)
        assert not engine.listening
        await engine.stop()
    asyncio.run(run())


def test_mic_unavailable(monkeypatch):
    async def run():
        engine = await setup_engine()
        engine.set_muted(True)
        engine.start_mic = True
        engine.set_muted(False)
        sd.InputStream.assert_called_once()
        await engine.stop()
    monkeypatch.setattr(sd, "InputStream", Mock(side_effect=sd.PortAudioError("no device")))
    asyncio.run(run())


def test_fft_spectrum_emits_independent_audio_frames_only_while_capturing():
    async def run():
        hud, audio_frames = [], []
        engine = await setup_engine(on_hud=hud.append, on_audio=audio_frames.append)
        engine.set_handsfree(True)
        # In hands-free standby (not actively capturing), audio must NOT spam state events.
        t = np.arange(1024, dtype=np.float32) / RATE
        quiet_tone = (0.01 * np.sin(2 * np.pi * 440.0 * t)).astype(np.float32)
        hud.clear()
        engine.feed_audio(quiet_tone)
        assert not audio_frames and not hud

        # During active PTT capture, independent HudAudioEvent frames carry 9-band FFT data
        # without clobbering state events.
        engine.ptt_down()
        tone = (0.12 * np.sin(2 * np.pi * 440.0 * t)).astype(np.float32)
        engine.feed_audio(tone)
        assert audio_frames, "Expected independent HudAudioEvent during capture"
        ev = audio_frames[-1]
        assert ev.type == "audio" and len(ev.bands) == 9 and ev.capture_id > 0
        assert 0.1 < ev.level < 0.98
        assert max(ev.bands[2:5]) > ev.bands[8] + 0.25
        # Only the initial listening state event was emitted, not per-frame state overwrites.
        assert len([e for e in hud if e.state == "listening"]) == 1
        await engine.stop()

    asyncio.run(run())


def test_waveform_click_commits_handsfree_audio():
    async def run():
        engine = await setup_engine()
        try:
            engine.set_handsfree(True)
            samples = np.ones(4 * FRAME, dtype=np.float32)
            engine.feed_audio(samples)
            assert engine.listening
            engine.toggle_once()
            assert not engine.listening
            await drain(engine)
            assert len(engine.asr.calls) == 1
            np.testing.assert_array_equal(engine.asr.calls[0], samples)
            assert engine.handsfree
        finally:
            await engine.stop()

    asyncio.run(run())


def test_waveform_only_short_command_keeps_a_brief_pause():
    async def run():
        engine = await setup_engine(on_audio=lambda frame: None, short_pause_frames=14)
        try:
            engine.set_handsfree(True)
            engine.feed_audio(np.ones(10 * FRAME))
            engine._last_partial -= 1
            engine.feed_audio(np.ones(FRAME))
            assert engine._partial_future is None
            engine.feed_audio(np.zeros(13 * FRAME))
            assert engine.listening
            engine.feed_audio(np.ones(6 * FRAME))
            engine.feed_audio(np.zeros(14 * FRAME))
            assert not engine.listening
            await drain(engine)
            engine.on_transcript.assert_awaited_once()
            assert engine.asr.calls[-1].size == (11 + 13 + 6 + 3) * FRAME
        finally:
            await engine.stop()

    asyncio.run(run())


def test_zipformer_warm_latency():
    import pytest
    from skydive.voice.engine import ZIPFORMER_DIR, ZipformerAsr

    if not ZIPFORMER_DIR.is_dir():
        pytest.skip("optional English model is not installed")
    pytest.importorskip("sherpa_onnx")
    model = ZipformerAsr()
    model.warm()
    audio = np.zeros(24000, np.float32)
    timings = []
    for _ in range(3):
        text, ms = model.transcribe(audio)
        assert not text
        timings.append(ms)
    print("Warm 1.5 s English ASR (ms)", timings)
    assert 0 < np.median(timings) < 150
