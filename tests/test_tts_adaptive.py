import asyncio
from statistics import median
from time import perf_counter
from unittest.mock import AsyncMock, Mock

import numpy as np
import pytest

from skydive.voice.engine import FRAME, VoiceEngine
from skydive.voice.tts import MODEL, LocalTts, clean_text


def test_clean_text():
    assert clean_text("# **Done**\n- Open [docs](https://example.org)\n• `now`") == "Done Open docs now"
    assert clean_text("1. _Hello_\n```python\nprint(1)\n```") == "Hello"


def test_missing_model(tmp_path):
    tts = LocalTts(model_path=tmp_path / "missing.onnx")
    callback = Mock()
    asyncio.run(tts.speak("Hello", on_speaking=callback))
    assert not tts.enabled
    callback.assert_not_called()


def test_stop(monkeypatch, tmp_path):
    async def run():
        started = asyncio.Event()
        killed = asyncio.Event()
        player = Mock(returncode=None)
        player.kill.side_effect = killed.set

        async def communicate(pcm):
            assert pcm == b"pcm"
            started.set()
            await killed.wait()
            player.returncode = -9

        player.communicate = communicate
        monkeypatch.setattr(asyncio, "create_subprocess_exec", AsyncMock(return_value=player))
        monkeypatch.setattr("shutil.which", lambda _: "pw-play")
        tts = LocalTts(model_path=tmp_path / "voice")
        tts.enabled = True
        tts._load = Mock(return_value=Mock())
        tts._synthesize = Mock(return_value=b"pcm")
        await asyncio.gather(tts.warm(), tts.warm())
        states = []
        task = asyncio.create_task(tts.speak("**Hello**", on_speaking=states.append))
        await asyncio.wait_for(started.wait(), 2)
        start = perf_counter()
        await tts.stop()
        assert killed.is_set() and perf_counter() - start < 0.020
        await asyncio.wait_for(task, 2)
        tts._load.assert_called_once()
        tts._synthesize.assert_called_once_with("Hello")
        assert states == [True, False] and tts.enabled

    asyncio.run(run())


@pytest.mark.skipif(not MODEL.exists(), reason="Optional Amy voice missing")
def test_real_synthesis():
    tts = LocalTts()
    asyncio.run(tts.warm())
    assert tts.enabled
    timings = []
    for _ in range(3):
        start = perf_counter()
        pcm = tts._synthesize("Opening your browser.")
        timings.append(1000 * (perf_counter() - start))
        assert len(pcm) > 8000 and any(pcm)
    print("Warm Piper synthesis (ms)", timings)
    assert median(timings) < 200


async def setup_engine(**kwargs):
    asr = Mock()
    asr.transcribe.return_value = ("done", 1)
    vad = Mock()
    vad.prob.side_effect = lambda frame: float(frame.mean())
    engine = VoiceEngine(AsyncMock(), asr=asr, vad=vad, start_mic=False, **kwargs)
    await engine.start()
    engine.set_handsfree(True)
    return engine


@pytest.mark.parametrize("speech,hangover", [(10, 10), (37, 10), (38, 16)])
def test_endpoint(speech, hangover):
    async def run():
        engine = await setup_engine()
        try:
            engine.feed_audio(np.ones(FRAME * speech))
            engine.feed_audio(np.zeros(FRAME * (hangover - 1)))
            assert engine.listening
            engine.feed_audio(np.zeros(FRAME))
            assert not engine.listening
            await asyncio.gather(*engine._tasks)
            engine.on_transcript.assert_awaited_once()
        finally:
            await engine.stop()

    asyncio.run(run())


def test_echo_and_barge_in():
    async def run():
        barge = AsyncMock()
        engine = await setup_engine(on_barge_in=barge)
        try:
            engine.set_tts_active(True)
            engine.vad.prob.side_effect = None
            engine.vad.prob.return_value = 0.75
            engine.feed_audio(np.ones(FRAME * 3))
            engine.vad.prob.return_value = 0.95
            engine.feed_audio(np.full(FRAME * 3, 0.01))
            assert not engine.listening
            barge.assert_not_called()
            engine.feed_audio(np.full(FRAME * 3, 0.1))
            assert engine.listening and engine._length == FRAME * 3
            await asyncio.gather(*engine._tasks)
            barge.assert_awaited_once_with()
            engine.cancel()
            engine.set_tts_active(False)
            engine.vad.prob.return_value = 0.65
            engine.feed_audio(np.full(FRAME * 2, 0.01))
            assert engine.listening
            barge.assert_called_once()
        finally:
            await engine.stop()

    asyncio.run(run())
