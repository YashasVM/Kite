import asyncio
import json
import sys
from dataclasses import replace
from pathlib import Path

import pytest

from kite.brain.subagents import BackgroundJobManager, parse_progress_line, suggest_followup
from kite.protocol import BackgroundJobSnapshot, ExecutionResult, HudJobsEvent


@pytest.mark.parametrize(
    "line, detail, progress",
    [
        ("\x1b[1;32mFetching 64%\x1b[0m", "Fetching 64%", 0.64),
        ("10%\r20%\r 100%\r \n", "100%", 1.0),
        ("(3/10) downloading", "(3/10) downloading", 0.3),
        ("[4/12] build", "[4/12] build", 1 / 3),
        ("[3/4] 12.5%", "[3/4] 12.5%", 0.125),
        ("0%", "0%", 0.0),
        ("0/2", "0/2", None),
        ("5/0", "5/0", None),
        ("5/4", "5/4", None),
        ("101%", "101%", None),
        ("  Checking keys...\n", "Checking keys...", None),
        ("x" * 90 + " 42%", "x" * 72, 0.42),
        ("\r\n", "", None),
    ],
)
def test_parse_progress_line(line, detail, progress):
    assert parse_progress_line(line) == (detail, progress)


def test_suggest_followup():
    obs = BackgroundJobSnapshot("1", "Installing OBS", kind="install", status="done", app_hint="obs")
    assert suggest_followup(obs) == ("OBS is installed. Want me to open it?", ("Open OBS", "Dismiss"))
    assert suggest_followup(replace(obs, app_hint="", title="Install gimp"))[1] == ("Open GIMP", "Dismiss")
    assert suggest_followup(replace(obs, kind="agent", app_hint="vlc"))[1] == ("Open VLC", "Dismiss")
    done = BackgroundJobSnapshot("2", "Build", status="done", output_tail="step 1\n  2 passed\n\n")
    assert suggest_followup(done) == ("Build finished. 2 passed", ("Dismiss",))
    assert suggest_followup(replace(done, output_tail="", detail="Ready"))[0] == "Build finished. Ready"
    err = replace(done, status="error", output_tail="working\n\x1b[31mMissing file\x1b[m\n ")
    assert suggest_followup(err) == ("Build failed: Missing file", ("Retry", "Dismiss"))
    assert suggest_followup(replace(err, output_tail=""))[0] == "Build failed."
    assert suggest_followup(replace(done, status="cancelled")) == ("Cancelled Build.", ())


def test_parallel_shell_progress_completion_and_expiry():
    async def run():
        events = []
        finished = []
        expired = asyncio.Event()

        async def changed(event):
            assert isinstance(event, HudJobsEvent)
            events.append(event)
            if not event.jobs:
                expired.set()

        manager = BackgroundJobManager(on_jobs_changed=changed, on_job_finished=finished.append,
                                       linger_s=0.08)
        try:
            first = await manager.spawn_shell("First", "printf '10%%\r64%%\r'; sleep 0.4; printf 'done'")
            second = await manager.spawn_shell("Second", [
                sys.executable, "-c",
                "import time,sys; print('[4/12] build',file=sys.stderr,flush=True); time.sleep(.4)",
            ])
            assert len(manager.active_jobs()) == 2
            assert [job["id"] for job in events[-1].jobs] == [first.id, second.id]
            await expired.wait()
            assert {job.id for job in finished} == {first.id, second.id}
            assert all(job.status == "done" and job.progress == 1 for job in finished)
            assert manager.get_job(first.id).output_tail == "10%\n64%\ndone"
            assert manager.get_job(second.id).output_tail == "[4/12] build"
            live = [job for event in events for job in event.jobs if job["status"] == "running"]
            assert any(job["progress"] == 0.64 for job in live)
            assert any(job["progress"] == 0.333 for job in live)
            assert any(job["status"] == "done" for event in events for job in event.jobs)
            assert not manager.active_jobs() and not manager.hud_event().jobs
            assert manager.recent_completed(1) == [finished[-1]]
            assert len(manager.context_summary()["completed_jobs"]) == 2
            json.dumps(manager.context_summary())
        finally:
            await manager.stop()

    asyncio.run(asyncio.wait_for(run(), 5))


def test_agent_alongside_shell_and_throttled_progress():
    async def run():
        observed = asyncio.Event()
        done = asyncio.Event()
        release = asyncio.Event()
        events = []
        results = []

        def changed(event):
            events.append(event)
            if any(job["detail"] == "Step 50" for job in event.jobs):
                observed.set()

        async def finished(job):
            results.append(job)
            done.set()

        async def runner(goal, report_progress):
            assert goal == "Check the output"
            report_progress("Starting")
            for i in range(1, 51):
                await report_progress(f"Step {i}", i / 100)
            await release.wait()
            return ExecutionResult(True, "Checked " + "x" * 100, "local", 10)

        manager = BackgroundJobManager(on_jobs_changed=changed, on_job_finished=finished)
        try:
            shell = await manager.spawn_shell("Wait", ["sleep", "30"])
            agent = await manager.spawn_agent("Review", "Check the output", runner=runner)
            await observed.wait()
            assert len(events) <= 4
            assert len(manager.context_summary()["active_jobs"]) == 2
            assert manager.get_job(agent.id).progress == 0.5
            release.set()
            await done.wait()
            final = results[0]
            assert final.kind == "agent" and final.status == "done"
            assert final.output_tail == "Checked " + "x" * 100
            assert final.detail == final.output_tail[:72]
            assert manager.get_job(shell.id).status == "running"
        finally:
            await manager.stop()
        assert not manager.hud_event().jobs

    asyncio.run(asyncio.wait_for(run(), 5))


def test_targeted_cancellation_and_capacity():
    async def run():
        finals = []
        manager = BackgroundJobManager(max_concurrent=4, on_job_finished=finals.append)
        try:
            obs = await manager.spawn_shell("Installing OBS", "exec sleep 30")
            other = await manager.spawn_shell("Other", ["sleep", "30"])
            hinted = await manager.spawn_shell("Media", "exec sleep 30", app_hint="vlc")
            newest = await manager.spawn_shell("Last", "exec sleep 30")
            assert obs.kind == hinted.kind == "install"
            assert len(manager.hud_event().jobs) == 3
            with pytest.raises(RuntimeError):
                await manager.spawn_agent("Overflow", "check", runner=None)
            assert await manager.cancel("unknown") is None
            assert (await manager.cancel("")).id == newest.id
            assert (await manager.cancel(other.id)).status == "cancelled"
            assert (await manager.cancel("obs")).id == obs.id
            assert (await manager.cancel("VLC")).id == hinted.id
            assert not manager.hud_event().jobs
            for title in ("More", "Work"):
                await manager.spawn_shell(title, "exec sleep 30")
            assert await manager.cancel_all() == 2
            assert await manager.cancel_all() == 0
            assert len(finals) == 6
            assert all(job.status == "cancelled" for job in finals)
        finally:
            await manager.stop()

    asyncio.run(asyncio.wait_for(run(), 5))


def test_timeout_kills_stubborn_descendant():
    async def run():
        done = asyncio.Event()
        manager = BackgroundJobManager(on_job_finished=lambda _: done.set())
        try:
            job = await manager.spawn_shell(
                "Stalled command", "trap '' TERM; sleep 30 & echo $!; wait", timeout_s=0.2,
            )
            await done.wait()
            final = manager.get_job(job.id)
            assert final.status == "error" and "timed out" in final.detail.lower()
            child = int(final.output_tail.splitlines()[0])
            stat = Path(f"/proc/{child}/stat")
            # The adopting init process may not have reaped the orphan yet.
            while stat.exists():
                try:
                    if stat.read_text().split()[2] == "Z":
                        break
                except FileNotFoundError:
                    break
                await asyncio.sleep(0.01)
        finally:
            await manager.stop()

    asyncio.run(asyncio.wait_for(run(), 4))


def test_failures_and_rolling_tail():
    async def run():
        done = asyncio.Event()
        results = []

        def finished(job):
            results.append(job)
            if len(results) == 3:
                done.set()

        async def failed(goal, report_progress):
            return ExecutionResult(False, goal, "error", 20)

        manager = BackgroundJobManager(on_job_finished=finished)
        try:
            job = await manager.spawn_shell("Build", "seq 50; printf 'broken' >&2; exit 2")
            agent = await manager.spawn_agent("Agent", "Unavailable", runner=failed)
            missing = await manager.spawn_shell("Missing", ["/nonexistent/kite-test-command"])
            await done.wait()
            assert all(result.status == "error" for result in results)
            assert manager.get_job(job.id).output_tail.splitlines() == [
                *map(str, range(12, 51)), "broken",
            ]
            assert manager.get_job(agent.id).output_tail == "Unavailable"
            assert manager.get_job(missing.id).detail
            assert len(manager.hud_event().jobs) == 3
        finally:
            await manager.stop()

    asyncio.run(asyncio.wait_for(run(), 5))


def test_install_detection_and_cancellation_before_start():
    async def run():
        manager = BackgroundJobManager()
        try:
            for command in (
                "pacman -S", ["yay", "-S"], "omarchy-pkg-add", "pip install", "uv pip install",
            ):
                # Cancel before the worker's first event loop turn. Never invoke a package manager.
                argv = ["echo", *command] if isinstance(command, list) else f"echo {command}"
                job = await manager.spawn_shell("Setup", argv)
                assert job.kind == "install"
                assert (await manager.cancel(job.id)).status == "cancelled"
            assert not manager.active_jobs()
            assert len(manager.recent_completed()) == 5
        finally:
            await manager.stop()

    asyncio.run(asyncio.wait_for(run(), 3))


def test_agent_cancellation_waits_for_cleanup_and_removes_pill_immediately():
    async def run():
        entered = asyncio.Event()
        cleaning = asyncio.Event()
        release = asyncio.Event()
        events = []
        finished = []

        async def runner(goal, report_progress):
            entered.set()
            try:
                await asyncio.Event().wait()
            finally:
                cleaning.set()
                await release.wait()

        manager = BackgroundJobManager(on_jobs_changed=events.append, on_job_finished=finished.append)
        try:
            job = await manager.spawn_agent("Work", "task", runner=runner)
            await entered.wait()
            cancel = asyncio.create_task(manager.cancel(job.id))
            await cleaning.wait()
            assert not events[-1].jobs
            assert not cancel.done()
            release.set()
            final = await cancel
            assert final.status == "cancelled"
            assert finished == [final]
        finally:
            release.set()
            await manager.stop()

    asyncio.run(asyncio.wait_for(run(), 3))
