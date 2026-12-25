import asyncio
from unittest.mock import AsyncMock, Mock, call, patch

import pytest

from kite.hypr.actions import LocalExecutor
from kite.hypr.apps import AppIndex
from kite.hypr.ipc import HyprClient, find_window_by_direction
from kite.protocol import (
    DesktopSnapshot,
    EscalateAction,
    LocalAction,
    MonitorInfo,
    WindowInfo,
)
from kite.router.context import (
    ConversationContext,
    MacroStore,
    SkillCache,
    UndoManager,
)
from kite.router.parser import SITE_URLS, CommandRouter, parse_number


@pytest.fixture(scope="module")
def router():
    return CommandRouter(AppIndex())


@pytest.fixture
def ctx(tmp_path):
    return ConversationContext(macros=MacroStore(tmp_path / "macros.toml"),
                               skill_cache=SkillCache(tmp_path / "skills.json"))


def test_full_number_range():
    small = ["zero", "one", "two", "three", "four", "five", "six", "seven", "eight", "nine", "ten", "eleven", "twelve", "thirteen", "fourteen", "fifteen", "sixteen", "seventeen", "eighteen", "nineteen"]
    tens = ["twenty", "thirty", "forty", "fifty", "sixty", "seventy", "eighty", "ninety"]
    for n in range(150 + 1):
        remainder = n % 100
        if remainder < 20:
            words = small[remainder]
        else:
            words = tens[remainder // 10 - 2]
            if remainder % 10:
                words += " " + small[remainder % 10]
        if n >= 100:
            words = "one hundred" + (" and " + words if remainder else "")
        assert parse_number(words) == parse_number(str(n)) == n
    assert parse_number("seventy-five") == 75
    assert parse_number("one hundred and fifty one") is None
    assert parse_number("for") is None


@pytest.mark.parametrize("phrase,action,args", [
    ("hundred percent the volume", "audio.adjust", {"percent": 100}),
    ("make the volume 100%", "audio.adjust", {"percent": 100}),
    ("volume 75", "audio.adjust", {"percent": 75}),
    ("volume to sixty", "audio.adjust", {"percent": 60}),
    ("boost volume to one hundred and twenty", "audio.adjust", {"percent": 120}),
    ("volume half", "audio.adjust", {"percent": 50}),
    ("volume zero", "audio.adjust", {"percent": 0}),
    ("brightness full", "brightness.adjust", {"percent": 100}),
    ("dimmer", "brightness.adjust", {"delta": -5}),
    ("brighter", "brightness.adjust", {"delta": 5}),
    ("turn it down", "audio.adjust", {"delta": -5}),
    ("softer", "audio.adjust", {"delta": -5}),
    ("louder", "audio.adjust", {"delta": 5}),
    ("turn it up", "audio.adjust", {"delta": 5}),
    ("switch to tab three", "tab.select", {"number": 3}),
    ("skip forward", "media.seek", {"seconds": 10}),
    ("rewind 10 seconds", "media.seek", {"seconds": -10}),
    ("zoom in", "browser.zoom", {"direction": "in"}),
    ("reset zoom", "browser.zoom", {"direction": "reset"}),
    ("scroll down", "scroll.step", {"dy": 3}),
    ("scroll up", "scroll.step", {"dy": -3}),
    ("scroll down a lot", "scroll.step", {"dy": 12}),
    ("keep scrolling up", "cruise.scroll", {"direction": "up"}),
    ("scroll faster", "cruise.speed", {"delta": 1}),
    ("close the right window", "window.close_dir", {"direction": "right"}),
    ("close the terminal on the right", "window.close_dir", {"direction": "right", "app_query": "foot"}),
    ("move focus right", "window.focus_dir", {"direction": "right"}),
    ("swap left", "window.swap_dir", {"direction": "left"}),
    ("split zen and terminal", "window.split", {"left": "zen", "right": "terminal"}),
    ("put zen and foot side by side", "window.split", {"left": "zen", "right": "foot"}),
])
def test_local(router, ctx, phrase, action, args):
    assert router.route(phrase, ctx) == LocalAction(0, action, args, phrase)


@pytest.mark.parametrize("phrase,action", [
    ("close this tab", "tab.close"), ("reopen closed tab", "tab.reopen"),
    ("open a new tab", "tab.new"), ("next tab", "tab.next"), ("previous tab", "tab.prev"),
    ("go back", "browser.back"), ("forward", "browser.forward"), ("reload", "browser.reload"),
    ("address bar", "browser.address"), ("find on page", "browser.find"),
    ("mute video", "media.mute_tab"), ("mute player", "media.mute_tab"),
    ("make this picture in picture", "window.pip"), ("pip this", "window.pip"),
    ("switch back", "workspace.prev"), ("previous workspace", "workspace.prev"),
    ("take me back", "kite.undo"), ("undo that", "kite.undo"),
    ("do that again", "kite.repeat"), ("one more time", "kite.repeat"),
])
def test_simple(router, phrase, action):
    assert router.route(phrase) == LocalAction(0, action, {}, phrase)


def test_sites(router):
    for site, url in SITE_URLS.items():
        phrase = f"go to {site} homepage"
        assert router.route(phrase) == LocalAction(1, "web.open", {"url": url}, phrase)
    for site, prefix in (("youtube", "/results?search_query="), ("github", "/search?q="),
                         ("youtube music", "/search?q=")):
        phrase = f"search {site} for C++ & Rust"
        assert router.route(phrase).args["url"] == SITE_URLS[site] + prefix + "C%2B%2B+%26+Rust"


def test_batch_and_speculation(router, ctx):
    route = router.route("workspace 2 and volume one hundred and twenty then open foot", ctx)
    assert [s.action for s in route.args["steps"]] == ["workspace.switch", "audio.adjust", "app.open"]
    assert route.args["steps"][1].args == {"percent": 120}
    assert router.route("close window then open browser", ctx).action == "batch"
    assert router.route("open zen and open a new tab", ctx).action == "batch"
    for phrase in ("open zen then click that", "volume 60 and read screen", "workspace 3 and"):
        result = router.route(phrase, ctx)
        assert isinstance(result, EscalateAction) and result.reason == "compound_command"
    for phrase in ("volume 151", "brightness 110", "volume to", "open zen on", "open zen and",
                   "workspace for", "search youtube for", "search for dogs", "tab 0"):
        assert not router.is_fast_local(phrase, ctx)
    for phrase in ("scroll down", "volume 35", "open terminal", "workspace three", "open youtube"):
        assert router.is_fast_local(phrase, ctx)


def test_followups_and_ttl(router, ctx):
    ctx.remember(router.route("brightness 40"), now=100)
    assert ctx.resolve_followup("seventy five percent", now=105).args == {"percent": 75}
    assert ctx.resolve_followup("a bit less", now=120).args == {"delta": -5}
    assert ctx.resolve_followup("higher", now=121) is None
    assert ctx.resolve_followup("again", now=159).action == "brightness.adjust"
    assert ctx.resolve_followup("again", now=161) is None
    ctx.remember(router.route("workspace 4"))
    ctx.remember(router.route("workspace 2"))
    assert router.route("the other one", ctx).args == {"workspace": 4}
    assert router.route("three", ctx).args == {"workspace": 3}
    ctx.remember(router.route("tab 2"))
    assert router.route("five", ctx).args == {"number": 5}
    ctx.remember(router.route("volume 5"))
    assert router.route("more", ctx).args == {"delta": 5}


def test_macros(router, ctx):
    ctx.macros.save_macro("coding mode", ["workspace 2", "open foot", "volume 60"])
    assert [s.action for s in router.route("Coding mode", ctx).args["steps"]] == [
        "workspace.switch", "app.open", "audio.adjust"]
    ctx.macros.path.write_text('[macros."quiet mode"]\nactions = ["volume 0"]')
    assert ctx.macros.match("coding mode") is None
    assert ctx.macros.match("quiet mode") == ["volume 0"]
    ctx.macros.save_macro("stop", ["volume 100"])
    assert router.route("stop", ctx).action == "kite.stop"
    ctx.macros.path.write_text("invalid toml")
    assert ctx.macros.match("stop") is None


def test_recipe_policy_and_persistence(router, ctx):
    cache = SkillCache(ctx.skill_cache.path, max_entries=2)
    for action in (["ask", "What?"], ["c", 20, 10], ["sh", "rm -rf /tmp/example"],
                   ["sh", ["bash", "-c", "rm file"]], ["h", "exec", "foo"], ["k", "ALT+F4"],
                   ["sh", "playerctl next; echo unsafe"], ["url", "file:///etc/passwd"]):
        assert not cache.record("bad", "zen", [["k", "CTRL+L"], action])
    assert not cache.record("bad", "zen", [])
    recipe = [["k", "CTRL+L"], ["h", "workspace", "2"], ["sh", "playerctl play"]]
    assert cache.record("Focus bar", "Zen", recipe)
    assert cache.record("second", "Zen", [["url", "https://example.com", None]])
    assert cache.lookup("please focus bar!", "zen") == recipe
    assert cache.lookup("focus bar", "foot") is None
    cache.record("third", "Zen", [["k", "CTRL+R"]])
    ctx.skill_cache = SkillCache(cache.path)
    assert ctx.skill_cache.lookup("second", "zen") is None
    ctx.active_app = "zen"
    assert router.route("focus bar", ctx).args == {"actions": recipe}


def desktop():
    monitor = MonitorInfo(0, "main", 100, 0, 2400, 1600, 2, True, 2)
    windows = (
        WindowInfo("0x1", "zen", "", 2, 100, 0, 600, 800),
        WindowInfo("0x2", "foot", "", 2, 700, 0, 600, 800),
        WindowInfo("0x3", "foot", "", 1, 600, 0, 600, 800),
        WindowInfo("0x4", "foot", "", 2, 1300, 0, 600, 800),
    )
    return DesktopSnapshot(2, "0x1", (monitor,), windows)


def test_window_actions(router):
    snap = desktop()
    assert find_window_by_direction(snap, "right", "foot") == snap.windows[1]
    assert find_window_by_direction(snap, "left") is None
    assert find_window_by_direction(snap, "right", "zen") is None

    async def check():
        hypr = AsyncMock(spec=HyprClient)
        hypr.snapshot.return_value = snap
        executor = LocalExecutor(hypr, router.apps, undo=UndoManager())
        for phrase in ("close the terminal on the right", "swap right", "focus right", "pip"):
            assert (await executor.execute(router.route(phrase))).ok
        assert hypr.dispatch_action.await_args_list == [call("closewindow", "address:0x2"), call("swapwindow", "address:0x2")]
        hypr.focus_address.assert_awaited_once_with("0x2")
        hypr.resize_active_exact.assert_awaited_once_with(400, 225)
        hypr.move_active_exact.assert_awaited_once_with(876, 551)
        assert (await executor.execute_undo()).ok
        assert hypr.pin_active.await_count == 2
        assert hypr.toggle_floating.await_count == 2
        assert (await executor.execute(router.route("split zen and terminal"))).ok
        assert hypr.move_active_exact.await_args_list[-2:] == [call(100, 0), call(700, 0)]
    asyncio.run(check())


def test_undo_and_batch(router, ctx):
    async def check():
        hypr, keys = AsyncMock(spec=HyprClient), AsyncMock()
        hypr.snapshot.return_value = desktop()
        executor = LocalExecutor(hypr, router.apps, keys, UndoManager(maxlen=2))
        with patch("kite.hypr.actions._run", return_value="Volume: 0.60") as run:
            result = await executor.execute(router.route("workspace 3 then volume 120 and close tab", ctx))
            assert result.ok
            run.assert_awaited_with("wpctl", "set-volume", "-l", "1.5", "@DEFAULT_AUDIO_SINK@", "120%")
            assert (await executor.execute_undo()).ok
            assert keys.key_combo.await_args_list == [call("CTRL+W"), call("CTRL+SHIFT+T")]
            assert (await executor.execute_undo()).ok
            run.assert_awaited_with("wpctl", "set-volume", "-l", "1", "@DEFAULT_AUDIO_SINK@", "60%")
            assert not (await executor.execute_undo()).ok
        assert (await executor.execute(router.route("workspace 3"))).ok
        assert (await executor.execute_undo()).ok
        hypr.workspace.assert_awaited_with(2)
    asyncio.run(check())


def test_media_fallback(router):
    async def check():
        hypr, keys = AsyncMock(spec=HyprClient), AsyncMock()
        hypr.snapshot.return_value = desktop()
        executor = LocalExecutor(hypr, router.apps, keys)
        player = "org.mpris.MediaPlayer2.firefox.instance_42"
        with patch("kite.hypr.actions._run", side_effect=[FileNotFoundError(), player + " 123", ""]) as run:
            assert (await executor.execute(router.route("next song"))).ok
            run.assert_awaited_with("busctl", "--user", "call", player, "/org/mpris/MediaPlayer2",
                                    "org.mpris.MediaPlayer2.Player", "Next")
        with patch("kite.hypr.actions._run", side_effect=FileNotFoundError()):
            assert (await executor.execute(router.route("pause"))).ok
            keys.key_combo.assert_awaited_once_with("space")
    asyncio.run(check())


def test_scroll_and_shortcuts(router, ctx):
    async def check():
        keys = AsyncMock()
        executor = LocalExecutor(AsyncMock(spec=HyprClient), router.apps, keys)
        for phrase in ("scroll down", "page up", "top of page", "keep scrolling up", "scroll faster", "stop"):
            assert (await executor.execute(router.route(phrase, ctx))).ok
        assert keys.scroll.await_args_list == [call(3), call(-1)]
        assert keys.key_combo.await_args_list == [call("Page_Up"), call("CTRL+Home")]
        assert executor._cruise is None
    asyncio.run(check())


def test_wait_uses_event_and_poll():
    async def check():
        hypr = HyprClient()
        reader, writer = asyncio.StreamReader(), Mock()
        writer.wait_closed = AsyncMock()
        waiting = asyncio.Event()
        async def snapshot():
            waiting.set()
            return desktop() if reader.at_eof() or hypr.snapshot.await_count > 1 else DesktopSnapshot(2, None, (), ())
        hypr.refresh = AsyncMock()
        hypr.snapshot = AsyncMock(side_effect=snapshot)
        with patch("asyncio.open_unix_connection", return_value=(reader, writer)):
            listener = asyncio.create_task(hypr._events())
            try:
                task = asyncio.create_task(hypr.wait_for_window("FOOT", 2))
                await asyncio.wait_for(waiting.wait(), 1)
                reader.feed_data(b"openwindow>>2,2,foot,foot\n")
                assert await asyncio.wait_for(task, 0.08) == desktop().windows[1]
            finally:
                listener.cancel()
                await asyncio.gather(listener, return_exceptions=True)
        hypr.snapshot.reset_mock()
        assert await hypr.wait_for_window("foot", 2, timeout=0.3) == desktop().windows[1]
        assert await hypr.wait_for_window("missing", timeout=0.01) is None
    asyncio.run(check())


def test_macro_actions_and_cache_execution(router, ctx):
    async def check():
        hypr, keys = AsyncMock(spec=HyprClient), AsyncMock()
        executor = LocalExecutor(hypr, router.apps, keys)
        ctx.macros.save_macro("focus bar", [["k", "CTRL+L"]])
        ctx.macros.save_macro("quiet", ["volume 20"])
        assert (await executor.execute(router.route("focus bar", ctx))).ok
        keys.key_combo.assert_awaited_once_with("CTRL+L")
        ctx.skill_cache.record("jump there", "foot", [["h", "workspace", "3"], ["sh", "playerctl next"]])
        ctx.active_app = "foot"
        with patch("kite.hypr.actions._run") as run:
            assert (await executor.execute(router.route("jump there", ctx))).ok
            hypr.dispatch_action.assert_awaited_once_with("workspace", "3")
            run.assert_awaited_once_with("playerctl", "next")
        invalid = LocalAction(0, "skill.replay", {"actions": [["k", "CTRL+R"], ["h", "exec", "foo"]]})
        assert not (await executor.execute(invalid)).ok
        assert keys.key_combo.await_count == 1
    asyncio.run(check())


def test_failed_undo_can_retry(router):
    async def check():
        hypr = AsyncMock(spec=HyprClient)
        hypr.snapshot.return_value = desktop()
        executor = LocalExecutor(hypr, router.apps, undo=UndoManager())
        assert (await executor.execute(router.route("move to workspace 5"))).ok
        hypr.focus_address.side_effect = [RuntimeError("busy"), None]
        assert not (await executor.execute_undo()).ok
        assert (await executor.execute_undo()).ok
        hypr.focus_address.assert_awaited_with("0x1")
        hypr.move_to_workspace.assert_awaited_with(2, follow=True)
        assert not (await executor.execute_undo()).ok
    asyncio.run(check())


def test_dispatch_exact_geometry():
    async def check():
        hypr = HyprClient()
        hypr.request = AsyncMock(return_value="ok")
        await hypr.pin_active()
        await hypr.resize_active_exact(300, 175)
        await hypr.move_active_exact(-150, 24)
        await hypr.dispatch_action("swapwindow", "address:0x123")
        assert hypr.request.await_args_list == [
            call('/dispatch hl.dsp.window.pin({action="toggle"})'),
            call("/dispatch hl.dsp.window.resize({x=300, y=175, relative=false})"),
            call("/dispatch hl.dsp.window.move({x=-150, y=24, relative=false})"),
            call('/dispatch hl.dsp.window.swap({target="address:0x123"})'),
        ]
    asyncio.run(check())
