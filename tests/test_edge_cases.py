import asyncio
import shlex
from unittest.mock import AsyncMock, Mock, patch

import pytest

from skydive.daemon import SkydiveDaemon
from skydive.hypr.actions import LocalExecutor
from skydive.hypr.apps import AppIndex
from skydive.hypr.ipc import HyprClient
from skydive.protocol import DesktopSnapshot, EscalateAction, LocalAction, WindowInfo
from skydive.router.parser import CommandRouter


@pytest.fixture(scope="module")
def router():
    return CommandRouter(AppIndex())


@pytest.mark.parametrize("phrase", [
    "Stop!", "Sky, cancel.", "abort", "never mind", "Nevermind!",
    "Sky dive, stop listening.", "close skydive", "Close Skydev.", "close sky",
])
def test_voice_interrupts_active_turn_and_invalidates_queue(phrase):
    async def check():
        daemon = SkydiveDaemon(enable_mic=False, enable_brain=False)
        daemon.voice = Mock()
        daemon.brain = AsyncMock()
        daemon.vinput = AsyncMock()
        daemon._on_hud_event = AsyncMock()
        daemon._on_hud_quit = AsyncMock()
        daemon._handsfree = True
        entered = asyncio.Event()

        async def busy(*args, **kwargs):
            entered.set()
            await asyncio.Event().wait()

        daemon.brain.run_task.side_effect = busy
        active = asyncio.create_task(daemon.handle_command("read this screen"))
        await asyncio.wait_for(entered.wait(), 1)
        assert daemon._op_lock.locked()
        queued = asyncio.create_task(daemon.handle_command("read the next page"))
        await asyncio.sleep(0)
        await asyncio.wait_for(daemon._on_voice_transcript(phrase, 25), 1)
        daemon.brain.interrupt.assert_awaited_once()
        daemon.vinput.release_all.assert_awaited_once()
        daemon.voice.cancel.assert_called_once()
        with pytest.raises(asyncio.CancelledError):
            await active
        assert (await queued).summary == "Interrupted"
        daemon.brain.run_task.assert_awaited_once()
        if "listening" in phrase:
            daemon.voice.set_handsfree.assert_called_once_with(False)
            assert not daemon._handsfree
        elif phrase.lower().startswith("close"):
            assert daemon._history[-1]["summary"] == "Closing Skydive"
        else:
            assert daemon._handsfree

    asyncio.run(check())


@pytest.mark.parametrize("alias", ["zenbrosen", "zen bowser", "zen brother", "sen browser"])
def test_parakeet_zen(router, alias):
    assert router.apps.resolve(alias).desktop_id == "zen.desktop"
    phrase = f"Skydev, open {alias} on work space too."
    assert router.route(phrase) == LocalAction(1, "app.open", {"app": "zen.desktop", "workspace": 2}, phrase)


@pytest.mark.parametrize("phrase,number", [
    ("work space too", 2), ("workspace to", 2), ("Sky dive, switch to workspace for", 4),
])
def test_workspace_homophones(router, phrase, number):
    assert router.route(phrase) == LocalAction(0, "workspace.switch", {"workspace": number}, phrase)


def test_preserve_normal_speech(router):
    assert router.route("move it to workspace for").args["workspace"] == 4
    assert router.route("search for sky dive workspace to").args == {"query": "sky dive workspace to"}
    assert router.route("set volume to 40").args == {"percent": 40}
    for phrase in ("volume too", "cancel my booking", "stop recording",
                   "open zen and search for cats then click images",
                   "open zen on workspace zero and go to example.com"):
        assert isinstance(router.route(phrase), EscalateAction)


@pytest.mark.parametrize("phrase,binary", [("next song", "playerctl"), ("brightness up", "brightnessctl")])
def test_missing_utility(router, monkeypatch, phrase, binary):
    monkeypatch.setenv("PATH", "/nonexistent")
    result = asyncio.run(LocalExecutor(Mock(), router.apps).execute(router.route(phrase)))
    assert not result.ok
    assert result.summary == result.detail == f"{binary} is not installed"


@pytest.mark.parametrize("phrase,url,target", [
    ("open Zen Browser on workspace 2 and search for Twitter", "https://www.google.com/search?q=Twitter", 2),
    ("open Twitter on Zen Browser", "https://twitter.com", 1),
    ("open zen bowser on work space too and go to example.org/Path?A=B", "https://example.org/Path?A=B", 2),
    ("open sen browser on workspace for and search for C++ & Python", "https://www.google.com/search?q=C%2B%2B+%26+Python", 4),
])
def test_targeted_zen(router, phrase, url, target):
    route = router.route(phrase)
    assert route.tier == 0
    hypr = AsyncMock(spec=HyprClient)
    existing = WindowInfo("0x1", "Zen", "", 1, 0, 0, 800, 600)
    launched = WindowInfo("0x2", "zen", "", target, 0, 0, 800, 600)
    hypr.snapshot.side_effect = [
        DesktopSnapshot(1, None, (), (existing,)),
        DesktopSnapshot(target, None, (), (existing, launched)),
    ]
    with patch("skydive.hypr.actions.shutil.which", return_value="/usr/bin/zen-browser"):
        result = asyncio.run(LocalExecutor(hypr, router.apps).execute(route))
    assert result.ok
    flag = "--new-tab" if target == 1 else "--new-window"
    hypr.launch_exec.assert_awaited_once_with(shlex.join(["zen-browser", flag, url]), workspace=target)
    if target == 1:
        hypr.workspace.assert_not_awaited()
        hypr.focus_address.assert_awaited_once_with(existing.address)
    else:
        hypr.workspace.assert_awaited_once_with(target)
        hypr.focus_address.assert_awaited_once_with(launched.address)
