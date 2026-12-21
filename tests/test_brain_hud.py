import asyncio
import json
import stat
import time
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from skydive.brain import codex_pool
from skydive.brain.codex_pool import CodexBrain, parse_action, parse_actions_text
from skydive.hud.server import HudServer
from skydive.protocol import DesktopSnapshot, ExecutionResult, HudEvent


@pytest.mark.parametrize(
    "action",
    [
        ["h", "workspace", "2"],
        ["h", "exec", "foot"],
        ["sh", ["wpctl", "status"]],
        ["url", "https://example.org/?a=1&b=2", 5],
        ["url", "http://localhost", None],
        ["wait", 100],
        ["wait", 3000],
        ["c", 959, 539],
        ["dc", 0, 0],
        ["rc", 10, 12],
        ["k", "CTRL+L"],
        ["s", -3],
        ["t", "hello"],
        ["v"],
        ["d", "Done"],
    ],
)
def test_actions(action):
    assert parse_action(json.dumps(action)) == action


@pytest.mark.parametrize(
    "action",
    [
        ["url", "file:///tmp", None],
        ["url", "https://", None],
        ["url", "https://example.org", True],
        ["wait", 99],
        ["wait", 3001],
        ["wait", 200.5],
        ["sh", ["", "arg"]],
        ["sh", ["cmd", 123]],
        ["sh", ["cmd", "bad\0arg"]],
        ["h", "exit", ""],
        ["h", "exec", "foot\nid"],
        ["h", "exec", "foot\0"],
        ["h", "exec", "foot\r"],
        ["c", True, 0],
        ["rc", 960, 10],
        ["dc", 0, 540],
        ["sh", []],
        ["s", 1.5],
        ["v", 1],
        "hello",
    ],
)
def test_reject(action):
    with pytest.raises(ValueError):
        parse_action(json.dumps(action))


def test_hud(tmp_path):
    async def run():
        stopped = asyncio.Event()
        path = tmp_path / "hud.sock"
        server = HudServer(stopped.set, path=path)
        await server.start()
        clients = []
        try:
            assert stat.S_IMODE(path.stat().st_mode) == 0o600
            first = HudEvent("listening", level=0.3)
            await server.broadcast(first)
            for _ in range(2):
                reader, writer = await asyncio.open_unix_connection(path)
                clients.append((reader, writer))
                assert await reader.readline() == first.to_json_line().encode()
            event = HudEvent("acting", "Open browser")
            await server.broadcast(event)
            for reader, writer in clients:
                assert await reader.readline() == event.to_json_line().encode()
            writer.write(b'invalid\n{"cmd":"stop"}\n')
            await writer.drain()
            await stopped.wait()
        finally:
            for _, writer in clients:
                writer.close()
            await server.stop()
        assert not path.exists()

    asyncio.run(asyncio.wait_for(run(), 3))


def test_vision_then_interrupt():
    class Brain(CodexBrain):
        async def _warm(self):
            pass

        async def _rpc(self, method, params):
            assert params["model"] == "gpt-6.3-astra"
            return {"thread": {"id": "test"}}

        async def _turn(self, thread, items, generation, frame_size):
            if len(items) == 1:
                return [["v"]], '["v"]'
            assert frame_size == (720, 960)
            assert json.loads(items[-1]["text"])["frame_size"] == [720, 960]
            assert items[0] == {"type": "image", "url": "data:image/jpeg;base64,anBn"}
            return [["c", 0, 0], ["t", "unexpected"], ["d", "done"]], "batch"

    async def run():
        brain = Brain()
        executed = []

        async def step(action):
            executed.append(action)
            await brain.interrupt()

        result = await brain.run_task(
            "click",
            lambda: "",
            lambda: SimpleNamespace(jpeg_bytes=b"jpg", width=720, height=960),
            step,
            use_astra=True,
        )
        assert not result.ok and result.summary == "Interrupted"
        assert executed == [["c", 0, 0]]

    asyncio.run(run())


def test_live_terra():
    async def run():
        brain = CodexBrain()
        try:
            start = time.monotonic()
            await brain.warm()
            spare = brain._spare_threads["gpt-6.1-terra"]
            warm_ms = (time.monotonic() - start) * 1000
            result = await brain.run_task(
                'Say hello and finish immediately with ["d","Hello!"].',
                lambda: DesktopSnapshot(1, None, (), ()),
                None,
                None,
            )
            await asyncio.gather(*brain._background)
            assert brain._spare_threads["gpt-6.1-terra"] != spare
            print(f"warm {warm_ms:.0f} ms, Terra {result.latency_ms:.0f} ms")
            assert (
                result.ok
                and result.tier == "terra"
                and "hello" in result.summary.lower()
            ), result
        finally:
            await brain.stop()

    asyncio.run(run())


def test_multi_action_batches():
    actions = [["app", "foot", 5], ["wait", 100], ["d", "Ready"]]
    assert parse_actions_text(json.dumps(actions)) == actions
    assert parse_actions_text("".join(map(json.dumps, actions))) == actions


@pytest.mark.parametrize("raises", [True, False])
def test_failure_replans_with_fresh_screen(raises):
    failed = ["app", "missing", 5]
    executed = []
    frames = []
    history = [{"user": str(i)} for i in range(9)]

    class Brain(CodexBrain):
        async def _warm(self):
            self._spare_threads["gpt-6.1-terra"] = "ready"

        async def _turn(self, thread, items, generation, frame_size):
            payload = json.loads(items[-1]["text"])
            assert payload["recent_history"] == history[-8:]
            if not payload["feedback"]:
                return [failed, ["t", "unsafe"], ["d", "Opened"]], "first"
            assert payload["feedback"] == [f"STEP FAILED: {json.dumps(failed)} -> missing window"]
            assert items[0]["type"] == "image" and len(frames) == 2
            return [["app", "foot", 5], ["d", "Recovered"]], "second"

    def step(action):
        executed.append(action)
        if action == failed:
            if raises:
                raise RuntimeError("missing window")
            return ExecutionResult(False, "missing window", "error", 0)
        return "ok"

    result = asyncio.run(Brain().run_task(
        "open", lambda: "", lambda: frames.append(1) or b"jpg", step,
        needs_vision=True, history=history,
    ))
    assert result.ok and result.summary == "Recovered"
    assert executed == [failed, ["app", "foot", 5]]


def test_daemon_waits_for_target_window_before_typing(monkeypatch):
    from unittest.mock import AsyncMock

    from skydive.daemon import SkydiveDaemon
    from skydive.hypr.actions import LocalExecutor
    from skydive.hypr.apps import AppEntry
    from skydive.protocol import EscalateAction, WindowInfo

    events = []
    app = AppEntry("foot.desktop", "Foot", ("foot",), "foot")
    wrong = WindowInfo("0x6", "foot", "", 6, 0, 0, 800, 600)
    right = WindowInfo("0x5", "Foot", "", 5, 0, 0, 800, 600)

    class Desktop:
        polls = 0

        async def snapshot(self):
            if events:
                self.polls += 1
            windows = (wrong, right) if self.polls >= 2 else (wrong,)
            return DesktopSnapshot(5, None, (), windows)

        async def launch_exec(self, command, workspace):
            events.append(("launch", command, workspace))

        async def focus_address(self, address):
            events.append(("focus", address))

    class Brain(CodexBrain):
        async def _warm(self):
            self._spare_threads["gpt-6.1-terra"] = "ready"

        async def _turn(self, thread, items, generation, frame_size):
            return [["app", "foot", 5], ["t", "hello"], ["d", "Typed"]], "batch"

    daemon = SkydiveDaemon(enable_mic=False)
    daemon.brain = Brain()
    daemon.hypr = Desktop()
    daemon.apps = SimpleNamespace(resolve=lambda name: app if name in ("foot", "foot.desktop") else None)
    daemon.local_exec = LocalExecutor(daemon.hypr, daemon.apps)
    daemon.router = SimpleNamespace(route=lambda _: EscalateAction())
    daemon.capturer = SimpleNamespace(grab=AsyncMock(return_value=b"screen"))
    daemon.vinput = SimpleNamespace(type_text=AsyncMock(side_effect=lambda text: events.append(("type", text))))
    monkeypatch.setattr("skydive.daemon.record_session_event", lambda _: None)
    result = asyncio.run(daemon.handle_command("open foot and type hello"))
    assert result.ok, result
    assert events == [("launch", "foot", 5), ("focus", "0x5"), ("type", "hello")]
    assert daemon._history[-1]["actions"] == [["app", "foot", 5], ["t", "hello"]]


@pytest.mark.parametrize("bad", ['["c",,1]', '["unknown"]', '[["v"],null]'])
def test_malformed_batch_rejects_trailing_success(bad):
    with pytest.raises(ValueError):
        parse_actions_text(bad + '["d","done"]')


def test_portrait_coordinates():
    assert parse_actions_text('[["c",719,959]]', (720, 960)) == [["c", 719, 959]]
    with pytest.raises(ValueError):
        parse_action(["c", 720, 0], (720, 960))


def test_queued_interrupt_and_empty_turn_limit():
    class Brain(CodexBrain):
        turns = 0

        async def _warm(self):
            self._spare_threads["gpt-6.1-terra"] = "ready"

        async def _turn(self, thread, items, generation, frame_size):
            self.turns += 1
            return [], ""

    async def run():
        brain = Brain()
        async with brain._lock:
            queued = asyncio.create_task(brain.run_task("queued", lambda: "", None, None))
            await asyncio.sleep(0)
            await brain.interrupt()
        assert (await queued).summary == "Interrupted"
        assert brain.turns == 0
        result = await brain.run_task("empty", lambda: "", None, None, max_steps=2)
        assert not result.ok and brain.turns == 4

    asyncio.run(run())


def test_rotated_snapshot_and_targeted_dispatch():
    from unittest.mock import AsyncMock

    from skydive.hypr.ipc import HyprClient

    async def run():
        client = HyprClient()
        monitor = dict(id=1, name="DP", x=0, y=0, width=1920, height=1080,
                       transform=3, scale=1, focused=True, activeWorkspace={"id": 2})
        replies = {"j/monitors": json.dumps([monitor]), "j/clients": "[]", "j/activewindow": "{}"}
        client.request = AsyncMock(side_effect=replies.__getitem__)
        first, second = await asyncio.gather(client.snapshot(), client.snapshot())
        assert first is second and client.request.await_count == 3
        assert (first.monitors[0].phys_width, first.monitors[0].phys_height) == (1080, 1920)
        await client.refresh(force=True)
        assert client.request.await_count == 6
        client.dispatch = AsyncMock()
        for suffix, follow in (("", "true"), ("silent", "false")):
            await client.dispatch_action("movetoworkspace" + suffix, "3,address:0xabc")
            client.dispatch.assert_awaited_with(
                f'hl.dsp.window.move({{workspace=3, window="address:0xabc", follow={follow}}})'
            )
        await client.dispatch_action("togglesplit")
        client.dispatch.assert_awaited_with('hl.dsp.layout("togglesplit")')

    asyncio.run(run())


@pytest.fixture
def brain_pool(tmp_path, monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path))
    for name in (".codex", ".codex-c", ".codex-b", ".codex-a", ".codex-second"):
        home = tmp_path / name
        home.mkdir()
        if name != ".codex-second":
            (home / "auth.json").touch()
    (tmp_path / ".codex-alias").symlink_to(tmp_path / ".codex")
    pool = codex_pool.CodexBrainPool()
    for worker in pool.workers:
        worker.run_task = AsyncMock(return_value=ExecutionResult(True, worker.account_name, "terra", 1))
    return pool


def test_pool_round_robin(brain_pool):
    async def run():
        return [(await brain_pool.run_task("test", None, None, None)).summary for _ in range(8)]

    assert asyncio.run(run()) == [".codex", ".codex-a", ".codex-b", ".codex-c"] * 2


@pytest.mark.parametrize("failure", [
    ExecutionResult(False, "429 rate limit exceeded", "error", 1),
    RuntimeError("usage limit reached"),
    BrokenPipeError(),
])
def test_pool_failover_and_cooldown(brain_pool, monkeypatch, failure):
    async def run():
        clock = SimpleNamespace(monotonic=lambda: 100)
        monkeypatch.setattr(codex_pool, "time", clock)
        first = brain_pool.workers[0].run_task
        first.side_effect = [failure, first.return_value]

        async def cycle():
            return [(await brain_pool.run_task("test", None, None, None)).summary for _ in range(3)]

        assert await cycle() == [".codex-a", ".codex-b", ".codex-c"]
        clock.monotonic = lambda: 399
        assert await cycle() == [".codex-a", ".codex-b", ".codex-c"]
        assert first.await_count == 1
        clock.monotonic = lambda: 400
        assert (await brain_pool.run_task("test", None, None, None)).summary == ".codex"

    asyncio.run(run())
