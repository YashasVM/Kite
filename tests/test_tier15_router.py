"""Tests for Kite Tier-1.5 constrained local computer-use router."""

from __future__ import annotations

import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from kite.brain.tier15_local import LocalTier15Router, Tier15Result
from kite.brain.tier15_schema import (
    compile_tier15_to_local,
    is_tier15_eligible,
    validate_tier15_action,
)
from kite.daemon import KiteDaemon
from kite.protocol import DesktopSnapshot, EscalateAction, ExecutionResult, LocalAction, WindowInfo


@pytest.mark.parametrize("phrase", [
    "summarize what's on my screen",
    "give me a 2 bullet summary of what is on my screen right now",
    "what app is open on my screen right now?",
    "explain why my battery drains fast",
    "what is the capital of Japan?",
    "click the subscribe button",
    "type hello world into discord",
    "install obs studio",
    "run git status",
    "close everything in workspace 3",
    "oh great uh",
    "one",
])
def test_eligibility_gate_skips_non_computer_use_and_vision(phrase):
    assert is_tier15_eligible(phrase) is False


@pytest.mark.parametrize("phrase", [
    "Uh okay, can it just open Zen Browser?",
    "Um can you open Zen Brother again?",
    "Okay, so can you just open a new tab in Zen and uh go to YouTube?",
    "hop over to workspace 3",
    "move this window to workspace 4 and follow",
    "focus discord",
    "scroll down a bit",
    "make this picture in picture",
])
def test_eligibility_gate_allows_computer_use_candidates(phrase):
    assert is_tier15_eligible(phrase) is True


def test_validate_and_compile_actions():
    window_map = {
        "w1": {"id": "w1", "ws": 1, "app": "zen", "title": "YouTube", "address": "0xaaa"},
        "w2": {"id": "w2", "ws": 2, "app": "foot", "title": "zsh", "address": "0xbbb"},
    }
    apps = SimpleNamespace(
        resolve=lambda q: SimpleNamespace(desktop_id="zen.desktop") if "zen" in q.lower() else None
    )

    assert validate_tier15_action(["defer", "luna"])
    assert compile_tier15_to_local(["defer", "luna"], transcript="summarize", window_map=window_map, app_index=apps) is None

    # Valid opaque window focus
    foc = compile_tier15_to_local(["focus", "w2"], transcript="focus foot", window_map=window_map, app_index=apps)
    assert isinstance(foc, LocalAction)
    assert foc.action == "skill.replay"
    assert foc.args["actions"] == [["h", "focuswindow", "address:0xbbb"]]

    # Hallucinated window ID is rejected safely
    assert compile_tier15_to_local(["focus", "w9"], transcript="focus foot", window_map=window_map, app_index=apps) is None

    # Hallucinated/uninstalled app is rejected safely
    assert compile_tier15_to_local(["app", "Photoshop", None, False], transcript="open photoshop", window_map=window_map, app_index=apps) is None

    # Valid installed app + workspace
    app_act = compile_tier15_to_local(["app", "Zen Browser", 2, False], transcript="open zen", window_map=window_map, app_index=apps)
    assert app_act == LocalAction(1, "app.open", {"app": "zen.desktop", "workspace": 2}, "open zen")

    # URL in new tab compiles to batch
    url_act = compile_tier15_to_local(["url", "https://www.youtube.com", None, True], transcript="yt", window_map=window_map, app_index=apps)
    assert url_act is not None and url_act.action == "batch"
    assert [s.action for s in url_act.args["steps"]] == ["tab.new", "web.open"]

    # Unsafe / malformed actions rejected
    assert not validate_tier15_action(["sh", "rm -rf /"])
    assert not validate_tier15_action(["url", "javascript:alert(1)", None, False])
    assert not validate_tier15_action(["ws", 99])
    assert not validate_tier15_action(["key", "SUPER+SHIFT+Q"])
    assert not validate_tier15_action(["batch", [["defer", "luna"], ["ws", 1]]])


def test_daemon_uses_tier15_and_falls_back_to_luna(monkeypatch):
    monkeypatch.setattr("kite.daemon.record_session_event", lambda _: None)

    async def run():
        d = KiteDaemon(enable_mic=False, enable_brain=False)
        d.hypr = SimpleNamespace(
            snapshot=AsyncMock(return_value=DesktopSnapshot(
                1, "0xaaa", (), (WindowInfo("0xaaa", "zen", "YouTube", 1, 0, 0, 1920, 1080),),
            )),
            workspace=AsyncMock(),
        )
        d.router = SimpleNamespace(route=lambda _: EscalateAction())
        d.local_exec = SimpleNamespace(execute=AsyncMock(return_value=ExecutionResult(True, "Workspace 3", "local", 5.0)))
        d.brain = SimpleNamespace(run_task=AsyncMock(return_value=ExecutionResult(True, "Summary from Luna", "luna", 1200.0)))
        d._on_hud_event = AsyncMock()
        d._play_earcon = lambda *a, **k: None

        # 1. Tier-1.5 hit -> executes locally without touching Luna
        d.tier15 = LocalTier15Router(enabled=False)
        d.tier15._ready = True
        d.tier15.route = AsyncMock(return_value=Tier15Result(
            LocalAction(1, "workspace.switch", {"workspace": 3}, "hop to workspace 3"),
            ["ws", 3], 95.0, False, "matched",
        ))
        r1 = await d.handle_command("hop to workspace 3")
        assert r1.ok and r1.tier == "tier1.5"
        d.brain.run_task.assert_not_awaited()

        # 2. Tier-1.5 defer -> falls cleanly through to Luna
        d.tier15.route = AsyncMock(return_value=Tier15Result(None, ["defer", "luna"], 0.1, True, "ineligible"))
        r2 = await d.handle_command("summarize what's on my screen")
        assert r2.ok and r2.tier == "luna"
        d.brain.run_task.assert_awaited_once()

    asyncio.run(run())
