import asyncio
import os
from time import perf_counter
from unittest.mock import AsyncMock, Mock, patch

import pytest

from kite.hypr.actions import LocalExecutor
from kite.hypr.apps import AppEntry, AppIndex
from kite.hypr.ipc import HyprClient
from kite.protocol import DesktopSnapshot, EscalateAction, LocalAction, WindowInfo
from kite.router.parser import CommandRouter


@pytest.fixture(scope="module")
def apps():
    return AppIndex()


@pytest.fixture(scope="module")
def router(apps):
    return CommandRouter(apps)


@pytest.mark.parametrize("query,desktop", [
    ("zen browser", "zen"), ("ZEN", "zen"), ("browser", "zen"), ("zen browsr", "zen"),
    ("terminal", "foot"), ("shell", "foot"), ("foot", "foot"), ("chrome", "chromium"),
    ("chromium", "chromium"), ("files", "folio"), ("explorer", "folio"),
])
def test_installed_apps(apps, query, desktop):
    assert apps.resolve(query).desktop_id == desktop + ".desktop"


def test_launch_command(apps):
    zen = apps.resolve("zen browser")
    assert zen.wm_class == "zen"
    assert "%u" not in zen.launch_command()
    assert "--blank-window" not in zen.launch_command()
    assert zen.launch_command(True).endswith(" --blank-window")
    assert apps.resolve("uninstalled nonexistent program") is None
    assert apps.resolve("") is None
    app = AppEntry("a.desktop", "A", ("a", "two words", "$(foo)"), "a")
    assert app.launch_command() == "a 'two words' '$(foo)'"


@pytest.mark.parametrize("n,word", list(enumerate("one two three four five six seven eight nine ten".split(), 1)))
def test_spoken_numbers(router, n, word):
    phrase = f"Hey, can you please switch to workspace number {word}?"
    assert router.route(phrase) == LocalAction(0, "workspace.switch", {"workspace": n}, phrase)


@pytest.mark.parametrize("phrase,name,args", [
    ("open it zen browser workspace number 2", "app.open", {"app": "zen.desktop", "workspace": 2}),
    ("Please launch terminal on workspace ten.", "app.open", {"app": "foot.desktop", "workspace": 10}),
    ("open browser", "app.open", {"app": "zen.desktop"}),
    ("focus chrome", "app.focus", {"app": "chromium.desktop"}),
    ("switch to zen browser", "app.focus", {"app": "zen.desktop"}),
    ("workspace two", "workspace.switch", {"workspace": 2}),
    ("go to workspace 8", "workspace.switch", {"workspace": 8}),
    ("move the active window to workspace three", "window.move", {"workspace": 3, "follow": False}),
    ("send it to workspace 5 and follow", "window.move", {"workspace": 5, "follow": True}),
    ("move to workspace 6 and switch to it", "window.move", {"workspace": 6, "follow": True}),
    ("close the window", "window.close", {}),
    ("toggle fullscreen", "window.fullscreen", {}),
    ("toggle floating", "window.float", {}),
    ("mute", "audio.mute", {"state": "1"}),
    ("unmute audio", "audio.mute", {"state": "0"}),
    ("toggle mute", "audio.mute", {"state": "toggle"}),
    ("volume up", "audio.adjust", {"delta": 5}),
    ("turn down the volume by ten percent", "audio.adjust", {"delta": -10}),
    ("set volume to 45%", "audio.adjust", {"percent": 45}),
    ("increase brightness by 15", "brightness.adjust", {"delta": 15}),
    ("brightness down", "brightness.adjust", {"delta": -5}),
    ("set screen brightness to 60 percent", "brightness.adjust", {"percent": 60}),
    ("pause music", "media.play_pause", {}),
    ("play pause", "media.play_pause", {}),
    ("next track", "media.next", {}),
    ("previous song", "media.prev", {}),
    ("open example.com", "web.open", {"url": "https://example.com"}),
    ("visit https://example.org/Path?A=B", "web.open", {"url": "https://example.org/Path?A=B"}),
    ("search the web for Python 3.13", "web.search", {"query": "Python 3.13"}),
    ("google fish and chips", "web.search", {"query": "fish and chips"}),
    ("copy", "keyboard.copy", {}),
    ("paste it", "keyboard.paste", {}),
])
def test_commands(router, phrase, name, args):
    tier = 1 if name.startswith(("web.", "app.")) else 0
    assert router.route(phrase) == LocalAction(tier, name, args, phrase)


@pytest.mark.parametrize("phrase", [
    "click on save", "press enter", "scroll down", "what's on screen?",
    "read this", "find on screen", "type hello", "open zen and click settings",
    "search for dogs then scroll", "drag the pointer",
])
def test_visual_escalation(router, phrase):
    result = router.route(phrase)
    assert isinstance(result, EscalateAction)
    assert result.needs_vision and result.transcript == phrase and result.reason


@pytest.mark.parametrize("phrase", [
    "", "open imaginary app", "please write a poem", "open zen and close terminal",
    "close window then open browser", "workspace zero", "set brightness to 130%",
    "open terminal and run rm", "open https://", "open browser on workspace 0",
])
def test_unknown(router, phrase):
    result = router.route(phrase)
    assert isinstance(result, EscalateAction)
    assert not result.needs_vision and result.transcript == phrase


def desktop():
    win = WindowInfo("0xabc", "Zen", "Test", 2, 0, 0, 800, 600)
    return DesktopSnapshot(1, None, (), (win,))


def test_launch_and_focus(apps, router):
    hypr = AsyncMock(spec=HyprClient)
    hypr.snapshot.return_value = desktop()
    executor = LocalExecutor(hypr, apps)
    for phrase in ("open zen on workspace 2", "focus zen", "open zen on workspace 6"):
        result = asyncio.run(executor.execute(router.route(phrase)))
        assert result.ok and result.latency_ms >= 0 and result.transcript == phrase
        hypr.focus_address.assert_awaited_with("0xabc")
    hypr.launch_exec.assert_not_awaited()
    # Explicit new window request opens a separate Zen window on workspace 6
    new_zen = WindowInfo("0xdef", "zen", "New", 6, 0, 0, 800, 600)
    hypr.snapshot.side_effect = [desktop(), DesktopSnapshot(6, None, (), (desktop().windows[0], new_zen))]
    result = asyncio.run(executor.execute(router.route("open zen in a new window on workspace 6")))
    assert result.ok
    hypr.workspace.assert_awaited_with(6)
    hypr.launch_exec.assert_awaited_once_with(apps.resolve("zen").launch_command(True), 6)
    hypr.snapshot.side_effect = None
    hypr.snapshot.return_value = desktop()
    result = asyncio.run(executor.execute(router.route("focus terminal")))
    assert not result.ok and result.tier == "error"
    assert hypr.launch_exec.await_count == 1


@pytest.mark.parametrize("phrase,argv", [
    ("mute", ("wpctl", "set-mute", "@DEFAULT_AUDIO_SINK@", "1")),
    ("volume down", ("wpctl", "set-volume", "-l", "1", "@DEFAULT_AUDIO_SINK@", "5%-")),
    ("brightness up", ("brightnessctl", "set", "5%+")),
    ("set brightness to 30", ("brightnessctl", "set", "30%")),
    ("next song", ("playerctl", "next")),
    ("previous track", ("playerctl", "previous")),
    ("pause", ("playerctl", "play-pause")),
    ("copy", ("wtype", "-M", "ctrl", "-k", "c", "-m", "ctrl")),
    ("paste", ("wtype", "-M", "ctrl", "-k", "v", "-m", "ctrl")),
    ("open example.com", ("xdg-open", "https://example.com")),
    ("search for foo & bar", ("xdg-open", "https://www.google.com/search?q=foo+%26+bar")),
])
def test_external_commands(apps, router, phrase, argv):
    with patch("kite.hypr.actions._run") as run, patch("kite.hypr.actions.shutil.which", return_value=None):
        result = asyncio.run(LocalExecutor(HyprClient(), apps).execute(router.route(phrase)))
        assert result.ok
        run.assert_awaited_once_with(*argv)


def test_missing_tool(apps, router):
    with patch("kite.hypr.actions._run", side_effect=FileNotFoundError("playerctl")):
        result = asyncio.run(LocalExecutor(HyprClient(), apps).execute(router.route("pause")))
        assert not result.ok and "playerctl" in result.detail


def test_dispatch():
    async def check():
        client = HyprClient()
        client.request = AsyncMock(return_value="ok")
        await client.workspace(6)
        await client.move_to_workspace(5)
        await client.focus_address("0xabc")
        await client.close_active()
        await client.toggle_floating()
        await client.toggle_fullscreen()
        await client.launch_exec('foo "quoted"', 6)
        assert [call.args[0] for call in client.request.await_args_list] == [
            "/dispatch hl.dsp.focus({workspace=6})",
            "/dispatch hl.dsp.window.move({workspace=5, follow=false})",
            '/dispatch hl.dsp.focus({window="address:0xabc"})',
            "/dispatch hl.dsp.window.close()",
            '/dispatch hl.dsp.window.float({action="toggle"})',
            '/dispatch hl.dsp.window.fullscreen({mode="fullscreen"})',
            r'/dispatch hl.dsp.exec_cmd("foo \"quoted\"", {workspace="6 silent"})',
        ]
        with pytest.raises(ValueError):
            await client.focus_address('0x0"}')
        client.request.return_value = "error: invalid dispatcher"
        with pytest.raises(RuntimeError):
            await client.workspace(6)
    asyncio.run(check())


def test_event_refresh():
    async def check():
        client = HyprClient()
        reader, writer = asyncio.StreamReader(), Mock()
        writer.wait_closed = AsyncMock()
        refreshed = asyncio.Event()
        async def refresh():
            refreshed.set()
        client.refresh = AsyncMock(side_effect=refresh)
        with patch("asyncio.open_unix_connection", return_value=(reader, writer)):
            task = asyncio.create_task(client._events())
            try:
                await asyncio.wait_for(refreshed.wait(), 1)
                refreshed.clear()
                reader.feed_data(b"workspace>>6\nactivewindowv2>>abc\n")
                await asyncio.wait_for(refreshed.wait(), 1)
                assert client.refresh.await_count == 2
            finally:
                task.cancel()
                with pytest.raises(asyncio.CancelledError):
                    await task
            writer.close.assert_called_once()
    asyncio.run(check())


@pytest.mark.skipif(not os.getenv("HYPRLAND_INSTANCE_SIGNATURE"), reason="No live Hyprland")
def test_live_snapshot_latency():
    async def check():
        client = HyprClient()
        await client.start()
        try:
            snapshot = await client.snapshot()
            assert snapshot.monitors
            assert any(m.focused and m.active_workspace == snapshot.active_workspace for m in snapshot.monitors)
            assert all(w.address.startswith("0x") for w in snapshot.windows)
            start = perf_counter()
            for _ in range(1000):
                await client.snapshot()
            elapsed = (perf_counter() - start) * 1000
            print(f"1000 cached snapshots took {elapsed:.3f} ms")
            assert elapsed < 100
        finally:
            await client.stop()
    asyncio.run(check())


def test_conversational_local_routes():
    from kite.hypr.apps import AppEntry
    from kite.router.parser import CommandRouter

    chrome = AppEntry("chromium.desktop", "Chromium", ("chromium", "chrome"), "chromium")
    apps = Mock()
    apps.resolve.side_effect = lambda q: chrome if q.strip().casefold() in ("chrome", "chromium") else None
    router = CommandRouter(apps)

    r1 = router.route("Kyte, can I just open up workspace number three?")
    assert isinstance(r1, LocalAction) and r1.action == "workspace.switch" and r1.args == {"workspace": 3}

    r2 = router.route("Uh can I just switch back to uh workspace number two?")
    assert isinstance(r2, LocalAction) and r2.action == "workspace.switch" and r2.args == {"workspace": 2}

    r3 = router.route("Okay, uh can you just open up uh Chrome here?")
    assert isinstance(r3, LocalAction) and r3.action == "app.open"
    assert r3.args == {"app": "chromium.desktop", "current_workspace": True}
