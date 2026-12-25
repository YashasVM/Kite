"""End-to-end tests for concurrent sub-agents, Live Activity handoffs, and Single Zen Window rule."""

import asyncio
import shlex
import sys
from unittest.mock import AsyncMock, Mock, patch

from kite.daemon import KiteDaemon
from kite.hypr.actions import LocalExecutor
from kite.hypr.apps import AppEntry, AppIndex
from kite.hypr.ipc import HyprClient
from kite.protocol import (
    DesktopSnapshot,
    ExecutionResult,
    LocalAction,
    MonitorInfo,
    WindowInfo,
)
from kite.router.parser import CommandRouter


def _make_daemon(tmp_path):
    daemon = KiteDaemon(enable_mic=False, enable_brain=False)
    daemon.context.skill_cache.path = tmp_path / "skill_cache.json"
    daemon.context.macros.path = tmp_path / "macros.toml"
    daemon.earcons.enabled = False
    daemon.jobs.linger_s = 0.05
    daemon.voice = Mock()
    daemon.voice.last_utterance_snr_db = 14.0
    daemon.brain = AsyncMock()
    daemon.vinput = AsyncMock()
    daemon.local_exec.vinput = daemon.vinput
    daemon.hypr = AsyncMock()
    daemon.local_exec.hypr = daemon.hypr
    daemon.hud = AsyncMock()
    daemon._on_hud_event = AsyncMock()
    daemon._emit_cue = AsyncMock()
    mon = MonitorInfo(0, "eDP-1", 0, 0, 1920, 1080, 1.25, True, 1)
    wins = (WindowInfo("0x1", "zen", "YouTube — Zen Browser", 1, 7, 33, 1500, 824, False, False, 100),)
    snap = DesktopSnapshot(1, "0x1", (mon,), wins)
    daemon.hypr.snapshot.return_value = snap
    daemon.hypr._cache = snap
    return daemon


def test_bg_install_concurrent_with_foreground_and_handoff(tmp_path):
    async def check():
        daemon = _make_daemon(tmp_path)
        obs_entry = AppEntry("obs.desktop", "OBS Studio", ("obs",), "com.obsproject.Studio")
        daemon.apps.scan = Mock(side_effect=lambda: daemon.apps.entries.__setitem__("obs.desktop", obs_entry))

        # 1. Model emits a non-destructive bg job simulating an OBS install with live % output
        script = (
            "import time, sys; "
            "print('downloading obs-studio 40%', flush=True); time.sleep(0.08); "
            "print('installing obs-studio 100%', flush=True)"
        )
        bg_cmd = [sys.executable, "-c", script]

        async def fake_run(transcript, get_snapshot, capture_frame, execute_step, **kwargs):
            await execute_step(["bg", "Installing OBS", bg_cmd, "obs"])
            return ExecutionResult(True, "", "luna", 50.0, transcript)

        daemon.brain.run_task.side_effect = fake_run
        r = await daemon.handle_command("install OBS")
        assert r.ok
        assert len(daemon.jobs.active_jobs()) == 1

        # 2. While OBS is installing in the background, user immediately uses Kite locally!
        r_list = await daemon.handle_command("what's running")
        assert r_list.ok and r_list.tier == "local"
        assert "Installing OBS" in r_list.summary

        # 3. Wait for background install to finish and hand off to main agent
        for _ in range(50):
            if not daemon.jobs.active_jobs() and daemon._last_finished_job is not None:
                break
            await asyncio.sleep(0.03)
        await asyncio.sleep(0.05)

        assert daemon._last_finished_job is not None
        assert daemon._last_finished_job.status == "done"
        daemon.apps.scan.assert_called()
        assert daemon.working_memory["pending_question"] == "OBS is installed. Want me to open it?"

        # Check HUD broadcast_jobs was called AND handoff card has "Open OBS" chip
        assert daemon.hud.broadcast_jobs.await_count >= 2
        handoff_events = [
            call.args[0] for call in daemon._on_hud_event.await_args_list
            if "OBS is installed" in call.args[0].summary
        ]
        assert handoff_events
        assert "Open OBS" in handoff_events[-1].chips

        # 4. Saying "yes" launches OBS locally!
        daemon.apps.names["obs"] = obs_entry
        daemon.local_exec.focus_launched = AsyncMock()
        r_open = await daemon.handle_command("yes")
        assert r_open.ok and r_open.tier == "local"
        assert "OBS" in r_open.summary
        await daemon.jobs.stop()

    asyncio.run(check())


def test_pkexec_bg_requires_confirmation_then_spawns_background(tmp_path):
    async def check():
        daemon = _make_daemon(tmp_path)

        async def fake_run(transcript, get_snapshot, capture_frame, execute_step, **kwargs):
            out = await execute_step(["bg", "Installing OBS", "pkexec pacman -S --noconfirm --needed obs-studio", "obs"])
            return ExecutionResult(True, out.question, "luna", 40.0, transcript)

        daemon.brain.run_task.side_effect = fake_run
        r = await daemon.handle_command("install OBS")
        assert r.ok
        assert daemon._pending_confirm is not None
        assert daemon._pending_confirm["bg"] is True
        assert not daemon.jobs.active_jobs()  # did NOT run before confirmation!

        # Swap command to harmless echo after confirmation check and approve via HUD
        daemon._pending_confirm["action"] = ["bg", "Installing OBS", [sys.executable, "-c", "print('100%')"], "obs"]
        confirm_id = daemon._pending_confirm["id"]
        await daemon._resolve_pending_confirm(confirm_id, True)
        await asyncio.sleep(0.15)
        assert daemon._last_finished_job is not None
        assert daemon._last_finished_job.title == "Installing OBS"
        await daemon.jobs.stop()

    asyncio.run(check())


def test_spawn_parallel_subagent_uses_run_subagent(tmp_path):
    async def check():
        daemon = _make_daemon(tmp_path)

        async def fake_subagent(goal, get_snapshot, execute_step, *, on_progress=None, max_steps=6):
            if on_progress:
                on_progress("Checking packages", 0.5)
            await asyncio.sleep(0.05)
            return ExecutionResult(True, "Found 3 updates available", "luna", 55.0, goal)

        daemon.brain.run_subagent.side_effect = fake_subagent

        async def fake_run(transcript, get_snapshot, capture_frame, execute_step, **kwargs):
            await execute_step(["spawn", "Checking updates", "Check pending pacman updates"])
            return ExecutionResult(True, "", "luna", 30.0, transcript)

        daemon.brain.run_task.side_effect = fake_run
        r = await daemon.handle_command("check updates in the background")
        assert r.ok

        for _ in range(40):
            if not daemon.jobs.active_jobs() and daemon._last_finished_job is not None:
                break
            await asyncio.sleep(0.03)
        await asyncio.sleep(0.05)

        daemon.brain.run_subagent.assert_awaited_once()
        assert daemon._last_finished_job.status == "done"
        assert "Found 3 updates available" in daemon._last_finished_job.output_tail
        await daemon.jobs.stop()

    asyncio.run(check())


def test_single_zen_browser_window_rule():
    router = CommandRouter(AppIndex())
    hypr = AsyncMock(spec=HyprClient)
    existing_zen = WindowInfo("0x10", "zen", "Main — Zen Browser", 1, 0, 0, 1500, 824)
    little_zen = WindowInfo("0x11", "zen", "YouTube — Little Zen", 2, 700, 33, 700, 824)
    # User is currently on workspace 2, single main Zen is on workspace 1!
    hypr.snapshot.return_value = DesktopSnapshot(2, "0x99", (), (existing_zen, little_zen))

    with patch("kite.hypr.actions.shutil.which", return_value="/usr/bin/zen-browser"):
        # 1. "open YouTube" MUST reuse main Zen window on ws 1 with --new-tab (NEVER --new-window!)
        route = router.route("open YouTube")
        assert isinstance(route, LocalAction) and route.action == "web.open"
        assert not route.args.get("new_window")
        res = asyncio.run(LocalExecutor(hypr, router.apps).execute(route))
        assert res.ok
        hypr.workspace.assert_awaited_with(1)
        hypr.focus_address.assert_awaited_with("0x10")
        hypr.launch_exec.assert_awaited_with(
            shlex.join(["zen-browser", "--new-tab", "https://www.youtube.com"]), workspace=1
        )

        # 2. With live Wayland input (vinput), open_zen MUST focus main Zen and open a tab
        # directly via CTRL+T + URL + Return so Zen 1.28+ cannot hijack --new-tab into Little Zen.
        hypr.reset_mock()
        hypr.snapshot.return_value = DesktopSnapshot(2, "0x99", (), (existing_zen, little_zen))
        vinput = AsyncMock()
        res_v = asyncio.run(LocalExecutor(hypr, router.apps, vinput=vinput).execute(route))
        assert res_v.ok
        hypr.workspace.assert_awaited_with(1)
        hypr.focus_address.assert_awaited_with("0x10")
        hypr.launch_exec.assert_not_awaited()
        vinput.key_combo.assert_any_await("CTRL+T")
        vinput.type_text.assert_awaited_once_with("https://www.youtube.com")
        vinput.key_combo.assert_any_await("Return")

        # 3. Explicit "open YouTube in a separate window" DOES open --new-window!
        hypr.reset_mock()
        new_zen = WindowInfo("0x12", "zen", "YouTube — Zen Browser", 2, 0, 0, 1500, 824)
        hypr.snapshot.side_effect = [
            DesktopSnapshot(2, "0x99", (), (existing_zen,)),
            DesktopSnapshot(2, "0x99", (), (existing_zen, new_zen)),
        ]
        route2 = router.route("open YouTube in a separate window")
        assert isinstance(route2, LocalAction) and route2.args.get("new_window") is True
        res2 = asyncio.run(LocalExecutor(hypr, router.apps).execute(route2))
        assert res2.ok
        hypr.launch_exec.assert_awaited_with(
            shlex.join(["zen-browser", "--new-window", "https://www.youtube.com"]), workspace=2
        )
