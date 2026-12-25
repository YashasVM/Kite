import asyncio
import json
import os
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, call

import pytest

from kite.brain import codex_pool
from kite.brain.codex_pool import ActionStreamParser, CodexBrain, parse_action
from kite.protocol import DesktopSnapshot, MonitorInfo, WindowInfo
from kite.vision import browser, capture, context, input as wi
from kite.vision.a11y import UiElement


def snapshot(app, title=""):
    active = WindowInfo("0x2", app, title, 1, 0, 0, 1000, 800)
    return DesktopSnapshot(1, active.address, (), (active,))


@pytest.mark.parametrize("app,title,category,site,hint", [
    ("zen", "Tutorial - YouTube — Zen", "browser", "youtube", "j/l=±10s"),
    ("zen-browser", "YouTube Music", "browser", "youtube_music", "SPACE=play/pause"),
    ("firefox", "GitHub", "browser", "github", "CTRL+SHIFT+T"),
    ("com.mitchellh.ghostty", "YouTube", "terminal", "other", "CTRL+SHIFT+C/V"),
    ("Code", "project", "editor", "other", "CTRL+P"),
    ("org.gnome.Nautilus", "", "files", "other", "F2"),
    ("Slack", "channel", "chat", "slack", "CTRL+K"),
    ("mpv", "clip", "media", "other", "SPACE"),
])
def test_app_context(app, title, category, site, hint):
    info = context.DesktopContextBuilder().detect_app_context(snapshot(app, title))
    assert (info["app_class"], info["title"], info["category"], info["site"]) == (
        app, title, category, site)
    assert hint in info["shortcuts"]


def test_enrich_active_only():
    builder = context.DesktopContextBuilder()
    tabs = "- 1.1 https://github.com/\n* 1.2 Video https://www.youtube.com/watch?v=123"
    obs = builder.enrich_snapshot("desktop", snap=snapshot("Zen"), browser_tabs=tabs,
                                  working_memory={"last": "video"}, ui_elements="e1",
                                  clipboard="https://example.org/")
    assert obs["active_app"]["site"] == "youtube"
    assert "CTRL+L" in obs["active_app"]["shortcuts"]
    assert obs["clipboard_preview"] == "https://example.org/"
    assert obs["working_memory"]["last"] == "video"
    assert builder.enrich_snapshot("desk", clipboard="password: abc") == {"desktop": "desk"}
    assert builder.detect_app_context(snapshot("kitty"), tabs)["site"] == "other"


@pytest.mark.parametrize("data,expected", [
    (b"search these terms", "search these terms"), (b"", ""), (b"\xff\x00", ""),
    (b"image\x00binary", ""), (b"z" * 201, ""), (b"a" * 8192, ""),
    (b"sk-proj-1234567890abcdef", ""), (b"ghp_abcdefghijklmnopqrstuv", ""),
    (b"Bearer xyz", ""), (b"-----BEGIN OPENSSH PRIVATE KEY-----", ""),
    (b"api_key=123", ""), (b"password: hunter2", ""), (b"eyJhbGc.eyJzdWI.abc", ""),
    (b"https://example.org/?access_token=1234", ""),
])
def test_clipboard(monkeypatch, data, expected):
    async def run():
        reader = asyncio.StreamReader()
        reader.feed_data(data)
        reader.feed_eof()
        proc = SimpleNamespace(stdout=reader, wait=AsyncMock(return_value=0),
                               returncode=None, kill=Mock(), communicate=AsyncMock())
        spawn = AsyncMock(return_value=proc)
        monkeypatch.setattr(context.asyncio, "create_subprocess_exec", spawn)
        assert await context.read_clipboard_preview() == expected
        assert spawn.await_args.args == ("wl-paste", "--no-newline", "--type", "text/plain")
        if len(data) > 800:
            proc.kill.assert_called_once()
    asyncio.run(run())


def test_clipboard_timeout(monkeypatch):
    async def run():
        proc = SimpleNamespace(stdout=asyncio.StreamReader(), returncode=None,
                               kill=Mock(), communicate=AsyncMock())
        monkeypatch.setattr(context.asyncio, "create_subprocess_exec", AsyncMock(return_value=proc))
        assert await context.read_clipboard_preview(timeout=0.005) == ""
        proc.kill.assert_called_once()
        proc.communicate.assert_awaited_once()
    asyncio.run(run())


@pytest.mark.parametrize("action", [
    *[["k", key] for key in "/.,-=[];'`+"],
    ["paste", "hello"], ["scroll_at", 400, 300, 5], ["wait_change", 1500],
    ["wait_change", 200], ["wait_change", 4000],
])
def test_new_actions(action):
    assert parse_action(json.dumps(action)) == action


@pytest.mark.parametrize("action", [
    *[["k", key] for key in (" ", "\n", "\0", "CTRL+", "CTRL + T", "bad+x", "//", "ctrl++a")],
    ["paste", "a\0b"], ["paste", 1], ["scroll_at", 960, 0, 1],
    ["scroll_at", -1, 2, 1], ["scroll_at", True, 0, 1], ["scroll_at", 1, 2, 101],
    ["scroll_at", 1, 2, False], ["scroll_at", 1, 2, 0], ["wait_change", 199],
    ["wait_change", 4001], ["wait_change", 200.0], ["wait_change", True],
])
def test_reject_invalid_actions(action):
    with pytest.raises(ValueError):
        parse_action(action)


@pytest.mark.parametrize("wrapped", [True, False])
def test_stream_parser_boundaries(wrapped):
    actions = [["k", "/"], ["paste", 'a " [ ] \\ b 🦜'], ["sh", ["echo", "]"]], ["d", ""]]
    text = json.dumps(actions) if wrapped else "\n".join(map(json.dumps, actions))
    for size in range(1, len(text) + 1):
        parser = ActionStreamParser()
        assert [a for i in range(0, len(text), size)
                for a in parser.feed(text[i:i + size])] == actions
    assert codex_pool.extract_complete_actions('["k","/"]["t","hi') == [["k", "/"]]
    assert ActionStreamParser().feed("Here is an answer") == []


class FakeBrain(CodexBrain):
    def __init__(self):
        super().__init__()
        self.started = []
        self.retired = []
        self.messages = []

    async def _warm(self):
        pass

    async def _create_thread(self, model):
        self.started.append(model)
        return str(len(self.started))

    async def _unsubscribe(self, thread):
        self.retired.append(thread)

    async def _rpc(self, method, params):
        assert method == "turn/start"
        self.current = params["threadId"]
        self.items = params["input"]
        return {"turn": {"id": "t"}}

    async def _read(self):
        message = self.messages.pop(0)
        if callable(message):
            message = message()
        if isinstance(message, str):
            method, params = "item/agentMessage/delta", {"delta": message}
        elif message is None:
            method, params = "turn/completed", {"turn": {"status": "completed"}}
        else:
            method, params = message
        return {"method": method, "params": dict(params, threadId=self.current, turnId="t")}


def test_parallel_snapshot_and_capture():
    async def run():
        brain = FakeBrain()
        brain.messages = ['["d","done"]', None]
        times = []

        async def observe(value):
            loop = asyncio.get_running_loop()
            start = loop.time()
            await asyncio.sleep(0.025)
            times.append((start, loop.time()))
            return value

        result = await brain.run_task("look", lambda: observe(snapshot("kitty")),
                                      lambda: observe(b"jpg"), None, needs_vision=True)
        assert result.ok
        assert max(t[0] for t in times) < min(t[1] for t in times)
        assert json.loads(brain.items[-1]["text"])["active_app"]["category"] == "terminal"
        assert brain.items[0]["url"] == "data:image/jpeg;base64,anBn"
    asyncio.run(run())


@pytest.mark.parametrize("stream", [True, False])
def test_stream_order_and_hud(stream):
    brain = FakeBrain()
    steps, events, trace = [], [], []

    def before_completed():
        assert steps == ([["k", "CTRL+L"]] if stream else [])
        assert any(e.state == "acting" for e in events) == stream
        return None

    brain.messages = ['["k","CTRL', '+L"]["paste","hi"]["k","ENTER"]["d",""]', before_completed]
    result = asyncio.run(brain.run_task("search", lambda: "", None, steps.append,
                                        stream_actions=stream, on_hud=events.append, on_trace=trace.extend))
    assert result.ok, result.summary
    assert steps == [["k", "CTRL+L"], ["paste", "hi"], ["k", "ENTER"]]
    assert [e.step for e in events if e.state == "acting"] == [1, 2, 3]
    assert [o["action"] for o in trace[0]["outcomes"]] == steps


def test_stream_failure_cancels_batch_and_replans():
    brain = FakeBrain()
    brain.messages = ['["k","/"]', '["k","CTRL+L"]["d","wrong"]', None, "Recovered", None]
    step = Mock(return_value=False)
    capture_frame = Mock(return_value=b"jpg")
    result = asyncio.run(brain.run_task("test", lambda: "", capture_frame, step))
    assert result.ok and result.summary == "Recovered"
    step.assert_called_once_with(["k", "/"])
    capture_frame.assert_called_once()
    assert "STEP FAILED" in brain.items[-1]["text"]


def test_stream_mismatch_does_not_replay():
    brain = FakeBrain()
    brain.messages = ['["k","/"]', ("item/completed", {
        "item": {"type": "agentMessage", "text": '["k","M"]["d","done"]'}}), None]
    steps = []
    result = asyncio.run(brain.run_task("test", lambda: "", None, steps.append))
    assert not result.ok and steps == [["k", "/"]]
    assert brain.retired == ["1"]


def test_reuse_rotation(monkeypatch):
    async def run():
        brain = FakeBrain()
        clock = SimpleNamespace(monotonic=lambda: 0)
        monkeypatch.setattr(codex_pool, "time", clock)

        async def task(**kwargs):
            brain.messages = ['["d","ok"]', None]
            assert (await brain.run_task("test", lambda: "", None, None, **kwargs)).ok
            return brain.current

        for _ in range(codex_pool.MAX_REUSED_TURNS):
            assert await task() == "1"
        assert brain.retired == ["1"]
        assert await task() == "2"
        clock.monotonic = lambda: 301
        assert await task() == "3"
        await brain.interrupt()
        assert await task() == "4"
        assert await task(use_astra=True) == "5"
        assert await task(reuse_thread=False) == "6"
        assert brain.retired == ["1", "2", "3", "4", "6"]
    asyncio.run(run())


def test_zen_cached_sessions(tmp_path, monkeypatch):
    recovery = tmp_path / browser._RECOVERY
    recovery.parent.mkdir()
    pinned = tmp_path / browser._ZEN_SESSIONS

    def write(path, url):
        tabs = [{"entries": [{"url": url}]}]
        session = {"windows": [{"tabs": tabs}]} if path == recovery else {"tabs": tabs}
        raw = json.dumps(session).encode()
        path.write_bytes(b"mozLz40\0" + len(raw).to_bytes(4, "little") + bytes([240, len(raw)-15]) + raw)

    write(recovery, "https://a.example/")
    write(pinned, "https://b.example/")
    decode = Mock(wraps=browser._decode_session)
    monkeypatch.setattr(browser, "_decode_session", decode)
    inspector = browser.ZenInspector(tmp_path)
    assert len(inspector.open_tabs()) == 2
    inspector.open_tabs()[0]["url"] = "mutated"
    assert inspector.active_tab()["url"] == "https://a.example/"
    assert decode.call_count == 2
    before = recovery.stat().st_mtime_ns
    write(recovery, "https://z.example/")
    os.utime(recovery, ns=(before, before + 1_000_000))
    assert inspector.active_tab()["url"] == "https://z.example/"
    before = pinned.stat().st_mtime_ns
    write(pinned, "https://longer.example/")
    os.utime(pinned, ns=(before, before))
    assert "longer" in inspector.compact_tabs()
    assert decode.call_count == 4


def test_keyboard_and_paste(monkeypatch):
    assert wi._combo_args("/") == ["-k", "slash"]
    assert wi._combo_args("+") == ["-k", "plus"]
    assert wi._combo_args("CTRL+SHIFT+T") == [
        "-M", "ctrl", "-M", "shift", "-k", "t", "-m", "shift", "-m", "ctrl"]
    run = AsyncMock()
    monkeypatch.setattr(wi, "_run", run)
    injector = wi.WaylandInput()
    for terminal, combo in [(False, "CTRL+V"), (True, "CTRL+SHIFT+V")]:
        asyncio.run(injector.paste_text("café", terminal=terminal))
        assert run.await_args_list[-2:] == [
            call("wl-copy", "--type", "text/plain;charset=utf-8", data="café".encode()),
            call("wtype", *wi._combo_args(combo))]
    run.side_effect = FileNotFoundError
    injector.type_text = AsyncMock()
    asyncio.run(injector.paste_text("fallback"))
    injector.type_text.assert_awaited_once_with("fallback")


def test_scroll_at(monkeypatch):
    async def run():
        injector = wi.WaylandInput()
        injector._sock = object()
        monitor = MonitorInfo(1, "test", 0, 0, 100, 100, 1)
        monkeypatch.setattr(wi, "_monitors", AsyncMock(return_value=[monitor]))
        monkeypatch.setattr(wi, "monotonic", lambda: 1)
        send = AsyncMock()
        monkeypatch.setattr(asyncio.get_running_loop(), "sock_sendall", send)
        await injector.scroll_at(10, 20, 3)
        expected = (wi._motion([monitor], 10, 20, 1000) + wi._msg(5, 5, 0)
                    + wi._msg(5, 7, 1000, 0, 3 * 15 * 256, 3) + wi._FRAME)
        send.assert_awaited_once_with(injector._sock, expected)
    asyncio.run(run())


def test_wait_for_change_across_widths(monkeypatch):
    monitor = MonitorInfo(1, "test", 0, 0, 960, 4, 1)

    def ppm(value):
        return b"P6\n960 4\n255\n" + bytes([value]) * (960 * 4 * 3)

    async def run():
        capturer = capture.ScreenCapturer()
        grab = AsyncMock(side_effect=[ppm(0), ppm(0), ppm(255), ppm(255), ppm(255)])
        monkeypatch.setattr(capture, "_run", grab)
        initial = await capturer.grab(monitor)
        frame = await capturer.wait_for_change(monitor, initial.frame_hash, poll_ms=1)
        assert frame.changed and frame.width == 960 and grab.await_count == 4
        assert frame.data_url().startswith("data:image/jpeg;base64,")
        timeout = await capturer.wait_for_change(monitor, timeout_ms=0)
        assert timeout.width == 480 and not timeout.changed
    asyncio.run(run())


def test_compact_click_target():
    element = UiElement("e1", "menu item", "Mute site", "", [100, 76, 84, 24], False, ["click"])
    assert element.compact_line() == 'e1 menu item "Mute site" @(142,88) [100,76,84,24] click'


def test_plain_text_and_wait_change():
    brain = FakeBrain()
    brain.messages = ['["wait_change",500]["v"]', None, 'See [results] here', None]
    steps = []
    capture_frame = Mock(return_value=b"jpg")
    result = asyncio.run(brain.run_task("navigate", lambda: "", capture_frame, steps.append))
    assert result.ok and result.summary == "See [results] here"
    assert steps == [["wait_change", 500]]
    capture_frame.assert_called_once()


def test_stream_timeout_rotates():
    async def run():
        brain = FakeBrain()

        def timeout():
            raise TimeoutError

        brain.messages = ['["k","CTRL+L"]', timeout, '["d","done"]', None]
        trace = []
        result = await brain.run_task("test", lambda: "", None, Mock(), on_trace=trace.extend)
        assert not result.ok and brain.retired == ["1"]
        assert trace[0]["outcomes"][0]["action"] == ["k", "CTRL+L"]
        result = await brain.run_task("next", lambda: "", None, None)
        assert result.ok and brain.current == "2"
    asyncio.run(run())


def test_native_lz4_and_fallback(monkeypatch):
    raw = b'{"tabs":[]}'
    data = b"mozLz40\0" + len(raw).to_bytes(4, "little") + bytes([len(raw) << 4]) + raw
    native = Mock(return_value=raw)
    monkeypatch.setattr(browser, "_lz4", SimpleNamespace(decompress=native, LZ4BlockError=RuntimeError))
    assert browser._decode_session(data) == raw
    native.assert_called_once_with(data[8:])
    native.side_effect = RuntimeError
    assert browser._decode_session(data) == raw
    with pytest.raises(ValueError):
        browser._decode_session(b"malformed")
    assert native.call_count == 2
