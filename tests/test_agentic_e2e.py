import asyncio
import json
from unittest.mock import AsyncMock, Mock

import pytest

from skydive.brain.codex_pool import CodexBrain, parse_action
from skydive.daemon import SkydiveDaemon
from skydive.protocol import DesktopSnapshot, WindowInfo
from skydive.vision.a11y import UiElement
from skydive.vision.capture import CapturedFrame


@pytest.fixture
def daemon(monkeypatch):
    monkeypatch.setattr("skydive.daemon.record_session_event", lambda _: None)
    d = SkydiveDaemon(enable_mic=False)
    d.brain = CodexBrain()
    d.brain._warm = AsyncMock()
    d.brain._create_thread = AsyncMock(return_value="test")
    d.brain.interrupt = AsyncMock()
    d.turns, d.payloads = [], []

    async def turn(thread, items, generation, size):
        d.payloads.append((items, json.loads(items[-1]["text"])))
        return [parse_action(a, size) for a in d.turns.pop(0)], "test"

    d.brain._turn = turn
    window = WindowInfo("abc", "zen", "", 5, 0, 0, 800, 600, pid=123)
    d.hypr.snapshot = AsyncMock(return_value=DesktopSnapshot(5, "abc", (), (window,)))
    d.capturer.grab = AsyncMock(return_value=CapturedFrame(
        b"screen", 400, 300, 10, 20, 800, 600, 0, 0, "", True))
    d.a11y.snapshot = AsyncMock(return_value=[
        UiElement("e1", "entry", "Search", "", [10, 20, 40, 20], True, [])])
    d.browser.compact_tabs = Mock(return_value="Zen tab")
    d.vinput = AsyncMock()
    d.tts = AsyncMock(enabled=True)
    d.hud.broadcast = AsyncMock()
    d._run_shell = AsyncMock(return_value="ran")
    return d


def test_observe_act_and_follow_up(daemon):
    d = daemon
    d.a11y.act = AsyncMock(side_effect=[dict(ok=True), dict(ok=False, bounds=[0, 0, 8, 6]),
                                        dict(ok=False, error="Unsupported action")])
    d.capturer.grab_crop = AsyncMock(return_value=CapturedFrame(
        b"crop", 120, 60, 30, 60, 60, 30, 0, 0, "", True))
    d.browser.search_history = Mock(return_value=[dict(title="Match", url="https://example.com")])
    d.turns = [
        [["el", "e1", "click"], ["el", "e1", "focus"], ["el", "e1", "fill", "abc"],
         ["drag", 1, 2, 3, 4], ["crop", 10, 20, 30, 15]],
        [["m", 10, 10], ["history", "example"]],
        [["ask", "Which one?"], ["sh", "unexpected"]],
        [["d", "Done"]],
    ]

    async def check():
        result = await d.handle_command("inspect this page")
        await asyncio.sleep(0)
        assert result.summary == d.hud.broadcast.call_args.args[0].summary == "Which one?"
        d.tts.speak.assert_awaited_once_with("Which one?", on_speaking=d.voice.set_tts_active)
        d._run_shell.assert_not_called()
        assert (await d.handle_command("first")).ok
        assert d.working_memory["pending_question"] is None

    asyncio.run(check())
    first = d.payloads[0][1]
    assert "Search" in first["ui_elements"] and first["browser_tabs"] == "Zen tab"
    assert d.a11y.snapshot.await_count == 4
    d.a11y.snapshot.assert_awaited_with(pid=123)
    d.a11y.act.assert_awaited_with("e1", "fill", "abc")
    assert [c.args for c in d.vinput.click.await_args_list] == [(4, 3), (30, 30)]
    d.vinput.type_text.assert_awaited_once_with("abc")
    d.vinput.drag.assert_awaited_once_with(12, 24, 16, 28)
    d.capturer.grab_crop.assert_awaited_once_with(None, 30, 60, 60, 30)
    assert d.payloads[1][0][0]["url"].endswith("Y3JvcA==")
    assert d.payloads[1][1]["frame_size"] == [120, 60]
    d.vinput.move.assert_awaited_once_with(35, 65)
    assert "https://example.com" in d.payloads[2][1]["feedback"][-1]
    assert d.payloads[3][1]["working_memory"]["pending_question"] == "Which one?"


@pytest.mark.parametrize("cmd", ["rm -rf x", ["rm", "-fr", "x"], "sudo true", "mkfs.ext4 x",
                                 "dd if=x", "shutdown now", "reboot", "poweroff", "kill -9 3",
                                 "git push --force", "git reset --hard"])
@pytest.mark.parametrize("reply", ["Yes!", "no"])
def test_confirm_once(daemon, cmd, reply):
    d = daemon
    d.turns = [[["sh", cmd], ["sh", "unexpected"], ["d", "wrong"]]]

    async def check():
        question = await d.handle_command("perform task")
        await asyncio.sleep(0)
        assert question.summary.startswith("Confirm: run ")
        d.tts.speak.assert_awaited_once_with(question.summary, on_speaking=d.voice.set_tts_active)
        d._run_shell.assert_not_called()
        result = await d.handle_command(reply)
        assert d._pending_confirm is None
        if reply == "no":
            assert result.summary == "Cancelled"
            d._run_shell.assert_not_called()
        else:
            d._run_shell.assert_awaited_once_with(cmd)

    asyncio.run(check())


def test_barge_in_and_steering(daemon):
    d = daemon

    async def check():
        await d.voice.on_barge_in()
        d.tts.stop.assert_awaited_once()
        entered = asyncio.Event()
        original = d.brain._turn

        async def blocked(*args):
            entered.set()
            await asyncio.Event().wait()

        d.brain._turn = blocked
        active = asyncio.create_task(d.handle_command("read this page"))
        await asyncio.wait_for(entered.wait(), 1)
        d.brain._turn = original
        d.turns = [[["d", "Corrected"]]]
        await asyncio.wait_for(d._on_voice_transcript("only the title", 10), 1)
        assert active.cancelled()
        d.brain.interrupt.assert_awaited_once()
        assert d.payloads[0][1]["request"] == "User interrupted previous task (read this page) with: only the title"

    asyncio.run(check())


def test_queued_yes_cannot_preapprove(daemon):
    d = daemon
    d.turns = [[["sh", "reboot"]], [["d", "New request"]]]

    async def check():
        entered, release = asyncio.Event(), asyncio.Event()
        original = d.brain._turn

        async def hold(*args):
            entered.set()
            await release.wait()
            return await original(*args)

        d.brain._turn = hold
        request = asyncio.create_task(d.handle_command("perform task"))
        await asyncio.wait_for(entered.wait(), 1)
        queued = asyncio.create_task(d.handle_command("yes"))
        await asyncio.sleep(0)
        release.set()
        assert (await request).summary.startswith("Confirm:")
        assert (await queued).summary == "Interrupted"
        assert (await d.handle_command("read this page")).summary == "New request"
        assert d._pending_confirm is None
        d._run_shell.assert_not_called()

    asyncio.run(check())


def test_tts_control_and_local_silence(daemon):
    d = daemon

    async def check():
        for enabled in (False, True):
            reader = asyncio.StreamReader()
            reader.feed_data(json.dumps(dict(cmd="tts", enabled=enabled)).encode() + b"\n")
            writer = Mock(drain=AsyncMock(), wait_closed=AsyncMock())
            await d._handle_ctl_client(reader, writer)
            assert json.loads(writer.write.call_args.args[0]) == dict(ok=True, tts=enabled)
            assert d.tts.enabled is enabled
        d.tts.stop.assert_awaited_once()
        d.hypr.workspace = AsyncMock()
        assert (await d.handle_command("workspace 6")).tier == "local"
        assert d.working_memory["previous_workspace"] == 5
        d.tts.speak.assert_not_called()

    asyncio.run(check())
