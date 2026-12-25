"""End-to-end integration tests for KiteDaemon's fast-lane, context, overlay cues, and cruise control."""

import asyncio
from unittest.mock import AsyncMock, Mock

from kite.daemon import KiteDaemon
from kite.protocol import (
    DesktopSnapshot,
    ExecutionResult,
    MonitorInfo,
    OverlayCue,
    WindowInfo,
)
from kite.vision.capture import CapturedFrame


def _make_daemon(tmp_path):
    daemon = KiteDaemon(enable_mic=False, enable_brain=False)
    daemon.context.skill_cache.path = tmp_path / "skill_cache.json"
    daemon.context.macros.path = tmp_path / "macros.toml"
    daemon.earcons.enabled = False
    daemon.voice = Mock()
    daemon.voice.last_utterance_snr_db = 14.0
    daemon.brain = AsyncMock()
    daemon.vinput = AsyncMock()
    daemon.local_exec.vinput = daemon.vinput
    daemon.hypr = AsyncMock()
    daemon.local_exec.hypr = daemon.hypr
    daemon.a11y = AsyncMock()
    daemon.a11y.snapshot.return_value = []
    daemon.browser = Mock()
    daemon.browser.compact_tabs.return_value = "* 1.1 YouTube https://www.youtube.com/watch?v=abc"
    daemon.capturer = AsyncMock()
    daemon._on_hud_event = AsyncMock()
    daemon._emit_cue = AsyncMock()
    mon = MonitorInfo(0, "eDP-1", 0, 0, 1920, 1080, 1.25, True, 1)
    wins = (
        WindowInfo("0x1", "zen", "YouTube — Zen Browser", 1, 7, 33, 756, 824, False, False, 100),
        WindowInfo("0x2", "foot", "zsh", 1, 773, 33, 756, 824, False, False, 101),
    )
    snap = DesktopSnapshot(1, "0x1", (mon,), wins)
    daemon.hypr.snapshot.return_value = snap
    daemon.hypr._cache = snap
    return daemon, snap


def test_followup_and_undo_fastlane(tmp_path, monkeypatch):
    async def check():
        daemon, _ = _make_daemon(tmp_path)
        calls = []

        async def fake_run(*argv):
            calls.append(argv)
            if argv[:2] == ("wpctl", "get-volume"):
                return "Volume: 0.50"
            return ""

        monkeypatch.setattr("kite.hypr.actions._run", fake_run)

        r1 = await daemon.handle_command("Hundred percent the volume.")
        assert r1.ok and r1.tier == "local"

        r2 = await daemon.handle_command("Seventy five percent.")
        assert r2.ok and r2.tier == "local"

        r3 = await daemon.handle_command("Sixty.")
        assert r3.ok and r3.tier == "local"

        r4 = await daemon.handle_command("undo")
        assert r4.ok and r4.tier == "local"
        assert "Undid volume" in r4.summary
        daemon.brain.run_task.assert_not_awaited()

        # Verify local fast-lane flashed emerald accent & speed badge
        last_hud = daemon._on_hud_event.await_args_list[-1].args[0]
        assert last_hud.accent == "local"
        assert "ms ⚡" in last_hud.badge

    asyncio.run(check())


def test_speaker_bleed_filtered_before_brain(tmp_path):
    async def check():
        daemon, _ = _make_daemon(tmp_path)
        daemon.voice.last_utterance_snr_db = 3.0
        long_yt = " ".join(["talking"] * 38)
        await daemon._on_voice_transcript(long_yt, 95.0, origin="vad")
        daemon.brain.run_task.assert_not_awaited()

        # Short low-SNR fragment without wake word or local match also filtered
        await daemon._on_voice_transcript("Magnum", 50.0, origin="vad")
        daemon.brain.run_task.assert_not_awaited()

    asyncio.run(check())


def test_tier2_text_first_vs_vision_and_new_steps(tmp_path):
    async def check():
        daemon, _ = _make_daemon(tmp_path)
        frame = CapturedFrame(b"\xff\xd8\xff", 960, 540, 0.0, 0.0, 1536.0, 864.0, 10.0, 5.0, "h1", True)
        frame2 = CapturedFrame(b"\xff\xd8\xff", 960, 540, 0.0, 0.0, 1536.0, 864.0, 10.0, 5.0, "h2", True)
        daemon.capturer.grab.return_value = frame
        daemon.capturer.wait_for_change.return_value = frame2
        daemon.ctx_builder.read_clipboard_preview = AsyncMock(return_value="https://github.com/YashasVM/Kite")

        seen_vision = []
        seen_obs = []

        async def fake_run(transcript, get_snapshot, capture_frame, execute_step, **kwargs):
            seen_vision.append(kwargs["needs_vision"])
            obs = await get_snapshot()
            seen_obs.append(obs)
            if kwargs["needs_vision"]:
                await capture_frame()
                await execute_step(["c", 480, 270])
                await execute_step(["paste", "hello world"])
                await execute_step(["scroll_at", 480, 270, 4])
                res_wc = await execute_step(["wait_change", 1000])
                assert res_wc == "screen changed"
            return ExecutionResult(True, "Done", "luna", 120.0, transcript)

        daemon.brain.run_task.side_effect = fake_run

        # Non-visual escalation stays text-first
        await daemon.handle_command("explain why my battery drains fast")
        assert seen_vision[-1] is False
        assert seen_obs[-1]["active_app"]["site"] == "youtube"
        assert seen_obs[-1]["clipboard_preview"] == "https://github.com/YashasVM/Kite"

        # Visual command requests vision + emits Ghost Cursor cues
        await daemon.handle_command("click on the foldable phones video")
        assert seen_vision[-1] is True
        daemon.vinput.click.assert_awaited_once()
        daemon.vinput.paste_text.assert_awaited_once_with("hello world", terminal=False)
        daemon.vinput.scroll_at.assert_awaited_once()
        cue_kinds = [call.args[0].kind for call in daemon._emit_cue.await_args_list]
        assert "click" in cue_kinds
        assert "scroll" in cue_kinds

    asyncio.run(check())


def test_cruise_control_and_emergency_stop(tmp_path):
    async def check():
        daemon, _ = _make_daemon(tmp_path)
        res = await daemon.handle_command("keep scrolling")
        assert res.ok and res.tier == "local"
        assert daemon.local_exec._cruise is not None
        last_hud = daemon._on_hud_event.await_args_list[-1].args[0]
        assert last_hud.kind == "cruise"
        assert last_hud.accent == "cruise"

        await daemon._on_hud_cruise_adjust("faster")
        assert daemon.local_exec._speed == 2

        await daemon._on_emergency_stop()
        assert daemon.local_exec._cruise is None

    asyncio.run(check())


def test_skill_cache_records_and_replays_tier2_locally(tmp_path):
    async def check():
        daemon, _ = _make_daemon(tmp_path)

        async def fake_run(transcript, get_snapshot, capture_frame, execute_step, **kwargs):
            await get_snapshot()
            trace = [{"outcomes": [{"action": ["k", "CTRL+L"], "ok": True, "result": "key CTRL+L"}]}]
            if kwargs.get("on_trace"):
                kwargs["on_trace"](trace)
            return ExecutionResult(True, "", "luna", 1100.0, transcript)

        daemon.brain.run_task.side_effect = fake_run

        r1 = await daemon.handle_command("focus the browser bar please")
        assert r1.ok and r1.tier == "luna"
        assert daemon.brain.run_task.await_count == 1

        # Second invocation hits SkillCache locally without calling CodexBrain!
        r2 = await daemon.handle_command("focus the browser bar please")
        assert r2.ok and r2.tier == "local"
        assert daemon.brain.run_task.await_count == 1

    asyncio.run(check())


def test_local_batch_history_is_json_serializable(tmp_path):
    import json

    async def check():
        daemon, _ = _make_daemon(tmp_path)
        r = await daemon.handle_command("switch to workspace 2 and fullscreen")
        assert r.ok and r.tier == "local"
        # Ensure history (including nested batch steps) serializes cleanly for subsequent Tier-2 turns
        encoded = json.dumps(list(daemon._history))
        assert "batch" in encoded
        assert "workspace.switch" in encoded

    asyncio.run(check())


def test_passive_waits_do_not_burn_step_budget():
    from kite.brain.codex_pool import CodexBrain

    class FakeBrain(CodexBrain):
        def __init__(self):
            super().__init__()
            self._turn_idx = 0

        async def _warm(self):
            self._spare_threads["gpt-6-luna"] = "t1"

        async def _turn(self, thread, items, generation, frame_size, on_action_stream=None):
            self._turn_idx += 1
            if self._turn_idx == 1:
                return [["k", "ENTER"], ["wait_change", 1000]], '["k","ENTER"]["wait_change",1000]'
            return [["wait", 200], ["k", "ESCAPE"], ["d", "All set"]], '["wait",200]["k","ESCAPE"]["d","All set"]'

    async def run():
        brain = FakeBrain()
        steps = []

        async def exec_step(action):
            steps.append(action[0])
            return "ok"

        res = await brain.run_task(
            "configure obs",
            lambda: {"desktop": "ws=1"},
            lambda: b"jpg",
            exec_step,
            max_steps=2,
            stream_actions=False,
        )
        assert res.ok and res.summary == "All set"
        assert steps == ["k", "wait_change", "wait", "k"]

    asyncio.run(run())


def test_codex_pool_fails_fast_on_timeout_and_error_event(tmp_path, monkeypatch):
    from kite.brain.codex_pool import CodexBrain, CodexBrainPool

    health_file = tmp_path / "account_health.json"
    monkeypatch.setattr("kite.brain.codex_pool._health_path", lambda: health_file)

    class ErrorEventBrain(CodexBrain):
        def __init__(self, name):
            super().__init__(codex_home=tmp_path / name)
            self._msgs = [
                {"method": "error", "params": {"threadId": "t1", "turnId": "u1", "willRetry": True, "error": {"message": "429 usage limit exceeded"}}},
            ]

        async def _warm(self):
            self._spare_threads["gpt-6-luna"] = "t1"

        async def _rpc(self, method, params):
            if method == "turn/start":
                return {"turn": {"id": "u1"}}
            return {}

        async def _read(self):
            return self._msgs.pop(0)

    class HealthyBrain(CodexBrain):
        def __init__(self, name):
            super().__init__(codex_home=tmp_path / name)

        async def _warm(self):
            self._spare_threads["gpt-6-luna"] = "t2"

        async def _turn(self, thread, items, generation, frame_size, on_action_stream=None):
            return [["d", "Recovered fast"]], '["d","Recovered fast"]'

    async def run():
        pool = CodexBrainPool(persist_health=True)
        pool.workers = [ErrorEventBrain(".codex"), HealthyBrain(".codex-3")]
        pool._persist_health = True
        pool._cooldown_until.clear()

        huds = []
        res = await pool.run_task(
            "test failover",
            lambda: {"desktop": "ws=1"},
            None,
            lambda a: "ok",
            on_hud=lambda e: huds.append(e.summary),
            max_steps=2,
        )
        assert res.ok and res.summary == "Recovered fast"
        assert "Switching account…" in huds
        assert health_file.is_file()

        # New pool instance loads persisted cooldown and skips .codex immediately!
        pool2 = CodexBrainPool(persist_health=True)
        pool2.workers = [ErrorEventBrain(".codex"), HealthyBrain(".codex-3")]
        pool2._persist_health = True
        pool2._cooldown_until.clear()
        pool2._load_health()
        assert list(pool2._worker_indices()) == [1]

    asyncio.run(run())


def test_cruise_stop_and_faster_never_hijacked_by_skill_cache(tmp_path):
    async def check():
        daemon, _ = _make_daemon(tmp_path)
        # Pollute skill cache directly to prove SkillCache refuses/ignores short scroll modifiers
        assert daemon.context.skill_cache.record("faster", "zen", [["s", 15]]) is False

        r1 = await daemon.handle_command("Keep scrolling down.")
        assert r1.ok and r1.tier == "local"
        assert daemon.local_exec._cruise is not None
        assert daemon.local_exec._speed == 1.0

        r2 = await daemon.handle_command("Faster.")
        assert r2.ok and r2.tier == "local"
        assert daemon.local_exec._speed == 2.0

        r3 = await daemon.handle_command("Keep scrolling down faster.")
        assert r3.ok and r3.tier == "local"
        assert daemon.local_exec._speed == 3.5

        # "Pause.", "Stop scrolling.", and frustrated multi-sentence "You are scrolling it. Stop scrolling." all stop cruise!
        r4 = await daemon.handle_command("Pause.")
        assert r4.ok and r4.tier == "local"
        assert daemon.local_exec._cruise is None

        await daemon.handle_command("Keep scrolling down.")
        assert daemon.local_exec._cruise is not None
        r5 = await daemon.handle_command("You are scrolling it. Stop scrolling.")
        assert r5.ok and r5.tier == "local"
        assert daemon.local_exec._cruise is None

        # Spoken shortcuts execute locally in ~1ms!
        r6 = await daemon.handle_command("Control W")
        assert r6.ok and r6.tier == "local"
        daemon.vinput.key_combo.assert_awaited_with("CTRL+W")

        r7 = await daemon.handle_command("Plus control O")
        assert r7.ok and r7.tier == "local"
        daemon.vinput.key_combo.assert_awaited_with("CTRL+O")

        r8 = await daemon.handle_command("Dill eat it.")
        assert r8.ok and r8.tier == "local"

        daemon.brain.run_task.assert_not_awaited()

    asyncio.run(check())


def test_long_filler_prefixed_command_not_dropped_as_bleed():
    from kite.voice.engine import is_likely_speaker_bleed

    # Real user command from daemon.log that was previously falsely dropped!
    cmd = (
        "Uh can you go to settings and make it the best possible settings for recording "
        "my screen on this laptop with smooth frame rate and crisp quality using my GPU "
        "so that everything looks super clean when I record tutorials"
    )
    assert is_likely_speaker_bleed(cmd, snr_db=15.4, has_wake=False, is_local_cmd=False, origin="vad") is False
