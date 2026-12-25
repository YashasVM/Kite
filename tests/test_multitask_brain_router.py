import asyncio
import json
from unittest.mock import AsyncMock, Mock

import pytest

from kite.brain.codex_pool import CodexBrain, CodexBrainPool, parse_action
from kite.protocol import EscalateAction, ExecutionResult, HudEvent, LocalAction
from kite.router.parser import CommandRouter


def test_background_actions():
    install = ["bg", "Installing OBS", "pkexec pacman -S --noconfirm obs-studio", "obs"]
    assert parse_action(json.dumps(install)) == install
    assert parse_action(["bg", " Installing OBS ", install[2], " obs "]) == install
    assert parse_action(install[:3]) == [*install[:3], ""]
    argv = ["cmd", "arg"]
    assert parse_action(["bg", " Build ", argv]) == ["bg", "Build", argv, ""]
    assert parse_action(["spawn", " Check logs ", " Inspect systemd journal "]) == [
        "spawn", "Check logs", "Inspect systemd journal",
    ]


@pytest.mark.parametrize("action", [
    ["bg", " ", "cmd"], ["bg", "x" * 81, "cmd"], ["bg", "bad\0", "cmd"],
    ["bg", "Build", " "], ["bg", "Build", "cmd\0"], ["bg", "Build", []],
    ["bg", "Build", [" ", "arg"]], ["bg", "Build", ["cmd", 1]],
    ["bg", "Build", ["cmd", "bad\0"]], ["bg", "Build", "cmd", None],
    ["bg", "Build", "cmd", "bad\0"], ["bg", "Build", "cmd", "", ""],
    ["spawn", "", "goal"], ["spawn", "bad\0", "goal"], ["spawn", "title", " "],
    ["spawn", "title", "bad\0"], ["spawn", "title", []], ["spawn", "title"],
])
def test_invalid_background_actions(action):
    with pytest.raises(ValueError):
        parse_action(action)


def test_background_hud_descriptions():
    brain = CodexBrain()
    brain._warm = AsyncMock()
    brain._create_thread = AsyncMock(return_value="test")
    actions = [["bg", "Build", "make", ""], ["spawn", "Check logs", "Inspect journal"], ["d", ""]]
    brain._turn = AsyncMock(return_value=(actions, "batch"))
    events = []
    result = asyncio.run(brain.run_task("start", lambda: "", None, Mock(), on_hud=events.append))
    assert result.ok
    assert [(e.kind, e.summary, e.command) for e in events if e.state == "acting"] == [
        ("action", "Starting Build", "Build"), ("action", "Spawning Check logs", "Check logs"),
    ]


@pytest.mark.parametrize("callback", [Mock, AsyncMock])
def test_subagent_prefers_idle_worker_and_forwards_progress(callback):
    async def run():
        pool = CodexBrainPool()
        busy, cooling, idle = pool.workers = [CodexBrain() for _ in range(3)]
        pool._cooldown_until[1] = float("inf")
        busy.run_task = AsyncMock()
        cooling.run_task = AsyncMock()
        progress = callback()
        snapshot, execute = Mock(), Mock()
        result = ExecutionResult(True, "Done", "luna", 1)

        async def work(*args, **kwargs):
            assert args == ("Inspect logs", snapshot, None, execute)
            assert kwargs["needs_vision"] is kwargs["stream_actions"] is kwargs["reuse_thread"] is False
            assert kwargs["max_steps"] == 3
            await kwargs["on_hud"](HudEvent("acting", summary="Reading logs", progress=0.5))
            return result

        idle.run_task = work
        async with busy._lock:
            assert await pool.run_subagent(
                "Inspect logs", snapshot, execute, on_progress=progress, max_steps=3,
            ) is result
        busy.run_task.assert_not_awaited()
        cooling.run_task.assert_not_awaited()
        progress.assert_called_once_with("Reading logs", 0.5)
        if isinstance(progress, AsyncMock):
            progress.assert_awaited_once()

    asyncio.run(run())


def test_stop_targets_only_foreground_worker():
    async def run():
        pool = CodexBrainPool()
        bg, fg = pool.workers = [CodexBrain(), CodexBrain()]
        bg.interrupt, fg.interrupt = AsyncMock(), AsyncMock()
        started, release = asyncio.Event(), asyncio.Event()

        async def background(*args, **kwargs):
            started.set()
            await release.wait()
            return ExecutionResult(True, "Finished", "luna", 1)

        async def foreground(*args, **kwargs):
            await pool.interrupt()
            return ExecutionResult(False, "Interrupted", "error", 1)

        bg.run_task, fg.run_task = background, foreground
        task = asyncio.create_task(pool.run_subagent("Inspect", None, None))
        await started.wait()
        pool._next_idx = 0  # Foreground must skip the worker running the sub-agent.
        assert (await pool.run_task("Open", None, None, None)).summary == "Interrupted"
        await pool.interrupt()
        fg.interrupt.assert_awaited_once()
        bg.interrupt.assert_not_awaited()
        release.set()
        assert (await task).ok
        await pool.interrupt(all_workers=True)
        bg.interrupt.assert_awaited_once()
        assert fg.interrupt.await_count == 2

    asyncio.run(asyncio.wait_for(run(), 2))


def test_subagent_preserves_foreground_conversation():
    async def run():
        pool = CodexBrainPool()
        worker = CodexBrain()
        pool.workers = [worker]
        worker._warm = AsyncMock()
        worker._create_thread = AsyncMock(side_effect=["main", "isolated"])
        worker._unsubscribe = AsyncMock()
        worker._turn = AsyncMock(return_value=([["d", "done"]], "done"))
        snapshot = Mock(return_value="")
        assert (await pool.run_task("First", snapshot, None, None)).ok
        assert (await pool.run_subagent("Inspect", snapshot, None)).ok
        assert (await pool.run_task("Follow-up", snapshot, None, None)).ok
        assert [call.args[0] for call in worker._turn.await_args_list] == ["main", "isolated", "main"]
        worker._unsubscribe.assert_awaited_once_with("isolated")

    asyncio.run(run())


@pytest.mark.parametrize("all_workers", [False, True])
def test_interrupt_with_one_worker_and_queued_jobs(all_workers):
    async def run():
        pool = CodexBrainPool()
        worker = CodexBrain()
        pool.workers = [worker]
        worker.interrupt = AsyncMock()
        started, release = asyncio.Event(), asyncio.Event()

        async def work(goal, *args, **kwargs):
            started.set()
            await release.wait()
            return ExecutionResult(True, goal, "luna", 1)

        worker.run_task = AsyncMock(side_effect=work)
        active = asyncio.create_task(pool.run_subagent("Busy", None, None))
        await started.wait()
        foreground = asyncio.create_task(pool.run_task("Open", None, None, None))
        background = asyncio.create_task(pool.run_subagent("Inspect", None, None))
        await asyncio.sleep(0)
        await pool.interrupt(all_workers=all_workers)
        assert worker.interrupt.await_count == int(all_workers)
        release.set()
        await active
        assert (await foreground).summary == "Interrupted"
        assert (await background).summary == ("Interrupted" if all_workers else "Inspect")
        assert worker.run_task.await_count == (1 if all_workers else 2)

    asyncio.run(asyncio.wait_for(run(), 2))


@pytest.mark.parametrize("phrase", [
    "what's running", "whats running", "what is running", "background tasks", "background jobs",
    "running tasks", "running jobs", "show background tasks", "active jobs", "active tasks",
])
def test_list_jobs(phrase):
    router = CommandRouter(Mock())
    assert router.route(phrase) == LocalAction(0, "jobs.list", {}, phrase)
    assert router.is_fast_local(phrase)


@pytest.mark.parametrize("phrase", [
    "cancel all background tasks", "stop all background tasks", "cancel all background jobs",
    "stop all background jobs", "cancel all jobs",
])
def test_cancel_all_jobs(phrase):
    router = CommandRouter(Mock())
    assert router.route(phrase) == LocalAction(0, "jobs.cancel_all", {}, phrase)
    assert router.is_fast_local(phrase)


@pytest.mark.parametrize("phrase,query", [
    ("cancel background task", ""), ("stop background task", ""), ("cancel background job", ""),
    ("stop the background task", ""), ("cancel installing obs", "obs"), ("stop installing OBS", "obs"),
    ("cancel downloading obs", "obs"), ("stop downloading obs studio", "obs studio"),
    ("cancel the obs install", "obs"), ("cancel the obs download", "obs"),
    ("cancel obs job", "obs"), ("cancel obs background task", "obs"),
])
def test_cancel_job(phrase, query):
    router = CommandRouter(Mock())
    assert router.route(phrase) == LocalAction(0, "jobs.cancel", {"query": query}, phrase)
    assert router.is_fast_local(phrase)


def test_distinguish_emergency_stop_and_unrelated_requests():
    router = CommandRouter(Mock())
    for phrase in ("stop", "cancel"):
        assert router.route(phrase) == LocalAction(0, "kite.stop", {}, phrase)
    for phrase in ("cancel my booking", "stop recording"):
        assert isinstance(router.route(phrase), EscalateAction)
        assert not router.is_fast_local(phrase)
