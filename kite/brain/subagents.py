"""Concurrent shell and agent jobs for the HUD shelf and working memory."""

from __future__ import annotations

import asyncio
import inspect
import logging
import os
import re
import shlex
import signal
import time
import uuid
from collections import deque
from dataclasses import dataclass, field, replace
from typing import Any

from kite.protocol import BackgroundJobSnapshot, ExecutionResult, HudJobsEvent

_LOG = logging.getLogger(__name__)
_ANSI = re.compile(r"\x1b\[[0-9;]*[A-Za-z]")
_PERCENT = re.compile(r"(?<![\d.-])(\d{1,3}(?:\.\d+)?)\s*%")
_RATIO = re.compile(r"(?<![\d-])(\d{1,12})\s*/\s*(\d{1,12})(?!\d)")
_INSTALL = re.compile(r"\b(?:(?:pacman|yay)\s+-S|omarchy-pkg-add\b|pip\s+install\b)")


def _clean(line: str) -> str:
    for part in reversed(_ANSI.sub("", line).split("\r")):
        if part.strip():
            return part.strip()
    return ""


def parse_progress_line(line: str) -> tuple[str, float | None]:
    detail = _clean(line)
    progress = None
    if match := _PERCENT.search(detail):
        percent = float(match[1])
        if percent <= 100:
            progress = percent / 100
    elif "%" not in detail:
        for match in _RATIO.finditer(detail):
            step, total = map(int, match.groups())
            if 0 < step <= total:
                progress = step / total
                break
    return detail[:72], progress


def _last_line(output: str, fallback: str = "") -> str:
    for text in (output, fallback):
        for line in reversed(text.splitlines()):
            if clean := _clean(line):
                return clean[:120]
    return ""


def suggest_followup(job: BackgroundJobSnapshot) -> tuple[str, tuple[str, ...]]:
    if job.status == "cancelled":
        return f"Cancelled {job.title}.", ()
    snippet = _last_line(job.output_tail, job.detail)
    if job.status == "error":
        message = f"{job.title} failed: {snippet}" if snippet else f"{job.title} failed."
        return message, ("Retry", "Dismiss")
    if job.status != "done":
        return "", ()
    if job.kind == "install" or job.app_hint:
        name = job.app_hint.strip() or re.sub(r"^install(?:ing)?\s+", "", job.title.strip(), flags=re.I)
        name = name.upper() if name.lower() in {"obs", "vlc", "gimp"} else name.title()
        return f"{name} is installed. Want me to open it?", (f"Open {name}", "Dismiss")
    return f"{job.title} finished." + (f" {snippet}" if snippet else ""), ("Dismiss",)


async def _notify(callback, value) -> None:
    if callback is None:
        return
    try:
        result = callback(value)
        if inspect.isawaitable(result):
            await result
    except Exception:
        _LOG.exception("Background job callback failed")


async def _terminate(proc: asyncio.subprocess.Process) -> None:
    # Drain the pipe during shutdown, even if the leader exits before its children.
    drain = asyncio.create_task(proc.communicate())
    try:
        os.killpg(proc.pid, signal.SIGTERM)
        deadline = time.monotonic() + 0.5
        while time.monotonic() < deadline:
            await asyncio.sleep(0.02)
            os.killpg(proc.pid, 0)
        os.killpg(proc.pid, signal.SIGKILL)
    except ProcessLookupError:
        pass
    finally:
        await drain


@dataclass
class _Job:
    snapshot: BackgroundJobSnapshot
    started: float
    worker: asyncio.Task[tuple[bool, str, str]] = field(init=False)
    finished: asyncio.Task[BackgroundJobSnapshot] = field(init=False)

    def current(self) -> BackgroundJobSnapshot:
        return replace(self.snapshot, elapsed_s=time.monotonic() - self.started)


class BackgroundJobManager:
    def __init__(
        self, *, on_jobs_changed=None, on_job_finished=None,
        max_concurrent: int = 4, linger_s: float = 2.6,
    ):
        self.on_jobs_changed = on_jobs_changed
        self.on_job_finished = on_job_finished
        self.max_concurrent = max_concurrent
        self.linger_s = linger_s
        self._running: dict[str, _Job] = {}
        self._completed: deque[BackgroundJobSnapshot] = deque(maxlen=40)
        self._lingering: dict[str, asyncio.Task] = {}
        self._progress_task: asyncio.Task | None = None
        self._last_progress = 0.0
        self._dirty = False

    def active_jobs(self) -> list[BackgroundJobSnapshot]:
        return [job.current() for job in self._running.values()]

    def recent_completed(self, limit: int = 5) -> list[BackgroundJobSnapshot]:
        return list(self._completed)[:max(0, limit)]

    def get_job(self, job_id: str) -> BackgroundJobSnapshot | None:
        if job := self._running.get(job_id):
            return job.current()
        return next((job for job in self._completed if job.id == job_id), None)

    def hud_event(self) -> HudJobsEvent:
        visible = [job.current() for job in self._running.values() if not job.worker.cancelling()]
        visible.extend(job for job in self._completed if job.id in self._lingering)
        return HudJobsEvent(jobs=tuple(job.to_hud_dict() for job in visible[:3]))

    def context_summary(self) -> dict[str, Any]:
        return {
            "active_jobs": [job.to_hud_dict() for job in self.active_jobs()],
            "completed_jobs": [job.to_hud_dict() for job in self.recent_completed()],
        }

    async def _emit(self) -> None:
        self._dirty = False
        await _notify(self.on_jobs_changed, self.hud_event())

    async def _flush_progress(self) -> None:
        while self._dirty:
            delay = self._last_progress + 0.125 - time.monotonic()
            if delay > 0:
                await asyncio.sleep(delay)
            if self._dirty:
                self._last_progress = time.monotonic()
                await self._emit()

    def _report(self, job: _Job, **changes) -> None:
        if job.snapshot.id not in self._running:
            return
        job.snapshot = replace(job.snapshot, **changes)
        self._dirty = True
        if self._progress_task is None or self._progress_task.done():
            self._progress_task = asyncio.create_task(self._flush_progress())

    async def _expire(self, job_id: str) -> None:
        await asyncio.sleep(self.linger_s)
        self._lingering.pop(job_id, None)
        await self._emit()

    async def _finish(self, job: _Job) -> BackgroundJobSnapshot:
        # Supervise separately so even cancellation before the worker starts is recorded.
        try:
            ok, detail, output = await job.worker
            if job.worker.cancelling():
                raise asyncio.CancelledError
            status = "done" if ok else "error"
        except asyncio.CancelledError:
            status, detail, output = "cancelled", "Cancelled", job.snapshot.output_tail
        except Exception as exc:
            status = "error"
            detail = str(exc) or type(exc).__name__
            output = "\n".join(filter(None, (job.snapshot.output_tail, detail)))

        final = replace(
            job.current(), status=status, detail=detail[:72], output_tail=output,
            progress=1.0 if status == "done" else job.snapshot.progress,
        )
        del self._running[final.id]
        self._completed.appendleft(final)
        if status != "cancelled" and self.linger_s > 0:
            self._lingering[final.id] = asyncio.create_task(self._expire(final.id))
        await self._emit()
        await _notify(self.on_job_finished, final)
        return final

    async def _start(self, title, kind, app_hint, command, work) -> BackgroundJobSnapshot:
        if len(self._running) >= self.max_concurrent:
            raise RuntimeError(f"Already running {self.max_concurrent} background jobs")
        snapshot = BackgroundJobSnapshot(
            id=uuid.uuid4().hex, title=title, kind=kind, started_at=time.time(),
            command=command, app_hint=app_hint,
        )
        job = _Job(snapshot, time.monotonic())
        self._running[snapshot.id] = job
        job.worker = asyncio.create_task(work(job))
        job.finished = asyncio.create_task(self._finish(job))
        await self._emit()
        return snapshot

    async def spawn_shell(
        self, title: str, command: str | list[str], *, kind: str = "shell",
        app_hint: str = "", timeout_s: float = 600.0,
    ) -> BackgroundJobSnapshot:
        cmd = command if isinstance(command, str) else shlex.join(command)
        if app_hint or title.lstrip().lower().startswith("install") or _INSTALL.search(cmd):
            kind = "install"
        argv = ["/bin/sh", "-c", command] if isinstance(command, str) else list(command)

        async def work(job: _Job):
            # Shield creation so cancellation cannot orphan a just-started session.
            launch = asyncio.create_task(asyncio.create_subprocess_exec(
                *argv, start_new_session=True, stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.STDOUT,
            ))
            try:
                proc = await asyncio.shield(launch)
            except asyncio.CancelledError:
                await _terminate(await launch)
                raise
            try:
                async with asyncio.timeout(timeout_s):
                    await self._read_output(job, proc.stdout)
                    code = await proc.wait()
            except TimeoutError:
                # A concurrent cancel must not interrupt the TERM-to-KILL escalation.
                cleanup = asyncio.create_task(_terminate(proc))
                try:
                    await asyncio.shield(cleanup)
                except asyncio.CancelledError:
                    await cleanup
                    raise
                raise TimeoutError(f"Timed out after {timeout_s:g}s") from None
            except BaseException:
                await _terminate(proc)
                raise
            detail = job.snapshot.detail or ("Done" if code == 0 else f"Exited with code {code}")
            return code == 0, detail, job.snapshot.output_tail

        return await self._start(title, kind, app_hint, cmd, work)

    async def _read_output(self, job: _Job, stream: asyncio.StreamReader) -> None:
        tail = deque(maxlen=40)
        pending = b""
        while True:
            chunk = await stream.read(8192)
            lines = re.split(rb"[\r\n]", pending + chunk)
            # Bound memory even for binary output or a command that never prints a newline.
            pending = lines.pop()[-65536:] if chunk else b""
            progress = job.snapshot.progress
            detail = ""
            for raw in lines:
                line = _clean(raw.decode(errors="replace"))
                if line:
                    tail.append(line[:2048])
                    detail, value = parse_progress_line(line)
                    if value is not None:
                        progress = value
            if detail:
                self._report(job, detail=detail, progress=progress, output_tail="\n".join(tail))
            if not chunk:
                return

    async def spawn_agent(
        self, title: str, goal: str, *, runner, app_hint: str = "",
    ) -> BackgroundJobSnapshot:
        async def work(job: _Job):
            # Both synchronous reporters and runners that await the callback are supported.
            ready = asyncio.get_running_loop().create_future()
            ready.set_result(None)

            def report_progress(detail: str, progress: float = -1.0):
                self._report(job, detail=detail[:72], progress=progress)
                return ready

            result: ExecutionResult = await runner(goal, report_progress)
            return result.ok, result.summary[:72], result.summary

        return await self._start(title, "agent", app_hint, "", work)

    async def cancel(self, job_id_or_query: str) -> BackgroundJobSnapshot | None:
        query = job_id_or_query.strip().casefold()
        job = self._running.get(job_id_or_query)
        if job is None:
            for candidate in reversed(self._running.values()):
                snap = candidate.snapshot
                if not query or query in snap.title.casefold() or query in snap.app_hint.casefold():
                    job = candidate
                    break
        if job is None:
            return None
        await self._cancel_jobs([job])
        return job.finished.result()

    async def _cancel_jobs(self, jobs: list[_Job]) -> None:
        changed = False
        for job in jobs:
            if not job.worker.cancelling() and job.worker.cancel():
                changed = True
        if changed:
            await self._emit()
        await asyncio.gather(*(asyncio.shield(job.finished) for job in jobs))

    async def cancel_all(self) -> int:
        jobs = list(self._running.values())
        await self._cancel_jobs(jobs)
        return len(jobs)

    async def stop(self) -> None:
        await self.cancel_all()
        tasks = list(self._lingering.values())
        self._lingering.clear()
        if self._progress_task is not None:
            tasks.append(self._progress_task)
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
        await self._emit()
