"""Skydive Linux unified asyncio daemon: Voice + Tier-0 Hyprland + Vision/Input + Codex Brain + HUD + Session Recorder."""

from __future__ import annotations

import asyncio
from collections import deque
from dataclasses import asdict, is_dataclass, replace
from datetime import datetime, timezone
import json
import logging
import os
import re
import shlex
import signal
import sys
import time
import uuid
from pathlib import Path
from typing import Any

_FILLER_ONLY = re.compile(
    r"^(?:uh+|um+|hm+|ah+|er+|mm+|mhm|mm-?hmm|uh-?huh|oh+|okay|ok|yeah|yep|yup|huh|right|well|so|"
    r"and|but|or|the|a|an|to|for|of|in|on|it|that|this|like|just|actually|hey|hi|hello)[.,!? ]*$",
    re.I,
)
_WAKE_WORD = re.compile(r"\b(?:sky\s*dive|sky\s*drive|skydrive|skydev|kydive|scydive|hey\s+sky)\b", re.I)
_URGENT_VOICE = re.compile(
    r"^(?:stop|cancel|abort|never\s*mind|(?:stop|pause)\s+(?:listening|scrolling|scroll)|(?:close|quit|exit|shut\s*down)\s+(?:sky\s*dive|skydev|yourself))$",
    re.I,
)
_EMERGENCY_ACTIONS = frozenset({"skydive.stop", "skydive.stop_listening", "skydive.quit", "cruise.stop"})
_VISUAL_HINT = re.compile(
    r"\b(?:click|tap|press|select|choose|pick|video|thumbnail|button|icon|menu|link|tab|"
    r"channel|edit|message|post|comment|song|play that|first|second|third|top|bottom|"
    r"left|right|screen|see|look|read|what(?:'s| is) on|summarize|scroll|drag|hover|"
    r"cursor|pointer|crop|zoom|mute\s+(?:youtube|tab|site|video|browser)|skip to)\b",
    re.I,
)
_FOLLOWUP_WINDOW_S = 12.0

from skydive.brain.codex_pool import AwaitReply, CodexBrainPool
from skydive.brain.subagents import BackgroundJobManager, suggest_followup
from skydive.brain.tier15_local import LocalTier15Router
from skydive.hud.server import HudServer
from skydive.hypr.actions import LocalExecutor
from skydive.hypr.apps import AppIndex
from skydive.hypr.ipc import HyprClient, find_window_by_direction
from skydive.protocol import (
    BackgroundJobSnapshot,
    CTL_SOCK,
    DesktopSnapshot,
    EscalateAction,
    ExecutionResult,
    HudAudioEvent,
    HudEvent,
    HudJobsEvent,
    LocalAction,
    OverlayCue,
    PID_FILE,
    RouteResult,
)
from skydive.context import ContextHarness
from skydive.router.context import ConversationContext, UndoManager
from skydive.router.parser import CommandRouter
from skydive.vision.a11y import A11yClient
from skydive.vision.browser import ZenInspector
from skydive.vision.capture import CapturedFrame, ScreenCapturer
from skydive.vision.context import DesktopContextBuilder
from skydive.vision.input import WaylandInput
from skydive.voice.earcons import EarconPlayer
from skydive.voice.engine import VoiceEngine, is_likely_speaker_bleed
from skydive.voice.tts import LocalTts

log = logging.getLogger("skydive")


_DESTRUCTIVE = re.compile(
    r"\b(?:sudo|pkexec|mkfs|shutdown|reboot|poweroff)\b|\bdd\s+if=|\bkill\s+-9\b|"
    r"\brm\s+(?=[^;&|\n]*-[a-z]*r)(?=[^;&|\n]*-[a-z]*f)|"
    r"\bgit\s+(?:push\b[^;&|\n]*\s(?:--force|-f)\b|reset\b[^;&|\n]*\s--hard\b)", re.I,
)


def sessions_dir() -> Path:
    d = Path.home() / ".local" / "share" / "skydive" / "sessions"
    d.mkdir(parents=True, exist_ok=True)
    return d


def _json_safe(value: Any) -> Any:
    if is_dataclass(value) and not isinstance(value, type):
        return asdict(value)
    if isinstance(value, dict):
        return {str(k): _json_safe(v) for k, v in value.items()}
    if isinstance(value, (list, tuple)):
        return [_json_safe(v) for v in value]
    return value


def record_session_event(entry: dict[str, Any]) -> None:
    """Append a structured JSONL session record for debugging and analysis."""
    try:
        day = datetime.now().strftime("%Y-%m-%d")
        path = sessions_dir() / f"{day}.jsonl"
        entry.setdefault("ts", datetime.now(timezone.utc).isoformat())
        with path.open("a", encoding="utf-8") as f:
            f.write(json.dumps(_json_safe(entry), ensure_ascii=False) + "\n")
    except Exception as exc:
        log.warning("Failed to record session entry: %s", exc)


class SkydiveDaemon:
    def __init__(self, *, enable_mic: bool = True, enable_brain: bool = True) -> None:
        self.enable_mic = enable_mic
        self.enable_brain = enable_brain

        self.hypr = HyprClient()
        self.apps = AppIndex()
        self.router = CommandRouter(self.apps)
        self.context = ConversationContext()
        self.undo = UndoManager()
        self.capturer = ScreenCapturer()
        self.vinput = WaylandInput()
        self.local_exec = LocalExecutor(self.hypr, self.apps, vinput=self.vinput, undo=self.undo)
        self.brain = CodexBrainPool()
        self.hud = HudServer(
            on_stop=self._on_emergency_stop,
            on_quit=self._on_hud_quit,
            on_toggle_handsfree=self._on_hud_toggle_handsfree,
            on_toggle_ptt=self._on_hud_toggle_ptt,
            on_confirm=self._on_hud_confirm,
            on_reject=self._on_hud_reject,
            on_submit_text=self._on_hud_submit_text,
            on_chip=self._on_hud_chip,
            on_cruise_adjust=self._on_hud_cruise_adjust,
            on_cancel_job=self._on_hud_cancel_job,
        )
        self.jobs = BackgroundJobManager(
            on_jobs_changed=self._on_jobs_changed,
            on_job_finished=self._on_job_finished,
        )
        self.a11y = A11yClient()
        self.browser = ZenInspector()
        self.ctx_builder = DesktopContextBuilder()
        self.tier15 = LocalTier15Router()
        self.tts = LocalTts(enabled=False)
        self.earcons = EarconPlayer(enabled=True)
        self._background = set()
        self._active_text = ""
        self._last_summary = ""
        self._last_finished_job: BackgroundJobSnapshot | None = None
        self._pending_job_action: dict[str, Any] | None = None
        self._pending_handoffs: deque[tuple[BackgroundJobSnapshot, str, tuple[str, ...]]] = deque(maxlen=4)
        self._cruise_direction = "down"
        self._pending_confirm = None
        self._workspace = None
        self._hud_revision = 0
        self._hud_state = "idle"
        self._hud_capture_id = 0
        self.working_memory = dict(
            previous_workspace=None, last_apps=[], last_urls=[],
            pending_question=None, pending_confirmation=None,
            active_jobs=[], completed_jobs=[],
        )
        self.voice = VoiceEngine(
            on_barge_in=self._on_barge_in,
            on_transcript=self._on_voice_transcript,
            on_hud=self._on_hud_event,
            on_audio=self._on_hud_audio,
            on_partial=self._on_voice_partial,
            start_mic=enable_mic,
            fast_commit_check=self._is_fast_local,
        )

        self._ctl_server: asyncio.AbstractServer | None = None
        self._stop_event = asyncio.Event()
        self._last_frame: CapturedFrame | None = None
        self._op_lock = asyncio.Lock()
        self._op_generation = 0
        self._active_task: asyncio.Task[Any] | None = None
        self._history: deque[dict[str, Any]] = deque(maxlen=8)
        self.hermes: ContextHarness | None = None
        try:
            kite_dir = Path(os.environ.get("KITE_DATA_DIR", Path.home() / ".kite"))
            self.hermes = ContextHarness.in_data_dir(kite_dir, session_id=f"kite_{os.getpid()}")
            # Hydrate recent_history across restarts so Kite never wakes up with amnesia.
            for rec in self.hermes.sessions.recent(8):
                self._history.append({
                    "user": rec.task,
                    "tier": rec.mode or "luna",
                    "summary": rec.summary or rec.error or rec.status,
                })
        except Exception as exc:
            log.warning("Hermes persistent context unavailable: %s", exc)
            self.hermes = None
        self._handsfree = False
        self._require_wake_word = False
        self._muted = False
        self._started_at = 0.0
        self._last_interaction_at = 0.0

    def _spawn(self, coro):
        task = asyncio.create_task(coro)
        self._background.add(task)
        task.add_done_callback(self._background.discard)

    async def _on_barge_in(self):
        await self.tts.stop()

    def _remember_open(self, kind, value):
        recent = self.working_memory["last_apps" if kind == "app" else "last_urls"]
        recent.append(value)
        del recent[:-5]

    def _observe_workspace(self, workspace):
        if self._workspace != workspace:
            self.working_memory["previous_workspace"] = self._workspace
            self._workspace = workspace

    async def start(self) -> None:
        t0 = time.perf_counter()
        self._started_at = time.time()

        self._spawn(self.a11y.start())
        self.apps.scan()
        await asyncio.gather(
            self.hypr.start(),
            self.hud.start(),
            self._connect_input(),
        )
        await self._start_ctl_server()
        PID_FILE().write_text(str(os.getpid()))

        warm_tasks: list[asyncio.Future[Any] | asyncio.Task[Any]] = [
            asyncio.create_task(self.voice.start(start_mic=self.enable_mic)),
        ]
        if self.enable_brain:
            warm_tasks.append(asyncio.create_task(self.brain.warm()))
        if self.tier15.available:
            warm_tasks.append(asyncio.create_task(self.tier15.start()))

        results = await asyncio.gather(*warm_tasks, return_exceptions=True)
        for r in results:
            if isinstance(r, Exception):
                log.warning("Warm-up warning: %s", r)

        boot_ms = (time.perf_counter() - t0) * 1000
        log.info("Skydive daemon ready in %.0f ms (pid=%d)", boot_ms, os.getpid())
        await self._on_hud_event(HudEvent(state="idle", summary=f"Ready ({boot_ms:.0f}ms)", tier="local"))

    async def _connect_input(self) -> None:
        try:
            await self.vinput.connect()
        except Exception as exc:
            log.warning("WaylandInput connect warning: %s", exc)

    async def _start_ctl_server(self) -> None:
        sock_path = CTL_SOCK()
        sock_path.unlink(missing_ok=True)
        self._ctl_server = await asyncio.start_unix_server(self._handle_ctl_client, path=str(sock_path))
        os.chmod(sock_path, 0o600)

    async def stop(self) -> None:
        self._stop_event.set()
        self.local_exec.stop_cruise()
        if self._active_task and not self._active_task.done():
            self._active_task.cancel()
        if self._ctl_server:
            self._ctl_server.close()
            await self._ctl_server.wait_closed()
        await self.jobs.stop()
        await self.tts.stop()
        for task in self._background:
            task.cancel()
        await asyncio.gather(*self._background, return_exceptions=True)
        await self.a11y.stop()
        if self.hermes is not None:
            self.hermes.close()
        CTL_SOCK().unlink(missing_ok=True)
        PID_FILE().unlink(missing_ok=True)
        await asyncio.gather(
            self.voice.stop(),
            self.brain.stop(),
            self.tier15.stop(),
            self.hud.stop(),
            self.hypr.stop(),
            return_exceptions=True,
        )
        try:
            await self.vinput.release_all()
        except Exception:
            pass

    async def wait_forever(self) -> None:
        await self._stop_event.wait()

    async def _on_hud_event(self, event: HudEvent) -> None:
        # Hands-free armed without an active capture stays compact idle
        if event.state == "listening" and event.capture_id == 0:
            event = replace(event, state="idle")
        self._hud_revision += 1
        self._hud_state = event.state
        self._hud_capture_id = event.capture_id
        event = replace(event, handsfree=self._handsfree, revision=self._hud_revision)
        await self.hud.broadcast(event)

    async def _on_hud_audio(self, audio: HudAudioEvent) -> None:
        if self._hud_state == "listening" and audio.capture_id == self._hud_capture_id:
            await self.hud.broadcast_audio(audio)

    async def _on_voice_partial(self, payload: tuple[str, int]) -> None:
        text, capture_id = payload
        if self._hud_state == "listening" and capture_id == self._hud_capture_id:
            await self._on_hud_event(
                HudEvent("listening", transcript=text, capture_id=capture_id)
            )

    def _sync_active_app(self) -> str:
        cruise_task = getattr(self.local_exec, "_cruise", None)
        self.context.cruise_active = bool(cruise_task is not None and not cruise_task.done())
        cache = getattr(self.hypr, "_cache", None)
        if isinstance(cache, DesktopSnapshot):
            win = next((w for w in cache.windows if w.address == cache.active_window), None)
            if win:
                self.context.active_app = win.app_class
                return win.app_class
        return self.context.active_app

    def _route_text(self, text: str) -> RouteResult:
        try:
            return self.router.route(text, context=self.context)
        except TypeError:
            return self.router.route(text)

    def _is_fast_local(self, text: str) -> bool:
        self._sync_active_app()
        return self.router.is_fast_local(text, context=self.context)

    def _play_earcon(self, name: str) -> None:
        if getattr(self.earcons, "enabled", False):
            self._spawn(self.earcons.play(name, on_playing=self.voice.set_tts_active))

    async def _emit_cue(self, cue: OverlayCue) -> None:
        try:
            await self.hud.broadcast_cue(cue)
        except Exception:
            log.debug("Overlay cue skipped", exc_info=True)

    async def _sync_cruise_hud(self) -> None:
        arrow = "↓" if self._cruise_direction == "down" else "↑"
        speed = getattr(self.local_exec, "_speed", 1)
        label = f"Scroll {arrow} {speed:g}×"
        await self._on_hud_event(
            HudEvent(
                state="acting",
                transcript=self._active_text or label,
                summary=label,
                tier="local",
                kind="cruise",
                accent="cruise",
                badge=label,
            )
        )

    async def _on_hud_toggle_ptt(self) -> None:
        self.voice.toggle_once()

    async def _on_hud_toggle_handsfree(self) -> None:
        self._handsfree = not self._handsfree
        self.voice.set_handsfree(self._handsfree)
        if self._handsfree:
            self._play_earcon("arm")
        await self._on_hud_event(
            HudEvent(
                state="idle",
                summary=f"Hands-free {'ON' if self._handsfree else 'OFF'}",
                tier="local",
            )
        )

    async def _on_jobs_changed(self, event: HudJobsEvent) -> None:
        self.working_memory.update(self.jobs.context_summary())
        try:
            await self.hud.broadcast_jobs(event)
        except Exception:
            log.debug("HUD jobs broadcast skipped", exc_info=True)

    async def _present_job_handoff(
        self, job: BackgroundJobSnapshot, message: str, chips: tuple[str, ...]
    ) -> None:
        self._last_summary = message
        if job.status == "done" and (job.kind == "install" or job.app_hint):
            self.working_memory["pending_question"] = message
            self._pending_job_action = {
                "job_id": job.id,
                "app_hint": job.app_hint or re.sub(r"^install(?:ing)?\s+", "", job.title, flags=re.I).strip(),
                "expires_at": time.monotonic() + 45.0,
            }
        await self._on_hud_event(
            HudEvent(
                state="done" if job.status == "done" else "error",
                transcript=job.title,
                summary=message,
                tier="local",
                accent="local" if job.status == "done" else "error",
                chips=chips,
                progress=1.0 if job.status == "done" else -1.0,
            )
        )
        if self.tts.enabled and message:
            self._spawn(self.tts.speak(message, on_speaking=self.voice.set_tts_active))

    async def _flush_pending_handoffs(self) -> None:
        if (
            not self._pending_handoffs
            or self._op_lock.locked()
            or self._pending_confirm
            or self._hud_state == "listening"
        ):
            return
        job, message, chips = self._pending_handoffs.popleft()
        await self._present_job_handoff(job, message, chips)

    async def _on_job_finished(self, job: BackgroundJobSnapshot) -> None:
        self.working_memory.update(self.jobs.context_summary())
        self._last_finished_job = job
        if job.status == "done" and (job.kind == "install" or job.app_hint):
            try:
                await asyncio.to_thread(self.apps.scan)
            except Exception:
                log.debug("App rescan after install skipped", exc_info=True)
        message, chips = suggest_followup(job)
        self._history.append({
            "user": f"[subagent:{job.title}]",
            "tier": "subagent",
            "summary": message,
            "job_id": job.id,
        })
        if job.status == "cancelled":
            return
        self._play_earcon("done" if job.status == "done" else "error")
        if self._op_lock.locked() or self._pending_confirm or self._hud_state == "listening":
            self._pending_handoffs.append((job, message, chips))
            return
        await self._present_job_handoff(job, message, chips)

    async def _on_hud_cancel_job(self, job_id: str) -> None:
        cancelled = await self.jobs.cancel(job_id)
        if cancelled:
            self._play_earcon("undo")

    async def _on_hud_submit_text(self, text: str) -> None:
        cleaned = text.strip()
        if cleaned:
            self._spawn(self.handle_command(cleaned, source="hud"))

    async def _on_hud_chip(self, action: str) -> None:
        raw = action.strip()
        key = raw.casefold()
        if key == "undo":
            self._spawn(self.handle_command("undo", source="hud"))
        elif key == "again":
            self._spawn(self.handle_command("again", source="hud"))
        elif key == "speak" and self._last_summary:
            self._spawn(self.tts.speak(self._last_summary, on_speaking=self.voice.set_tts_active))
        elif key == "dismiss":
            self._pending_job_action = None
            self.working_memory["pending_question"] = None
            await self._on_hud_event(HudEvent(state="idle"))
        elif key == "retry" and self._last_finished_job and self._last_finished_job.command:
            prev = self._last_finished_job
            self._spawn(self.jobs.spawn_shell(prev.title, prev.command, app_hint=prev.app_hint))
            await self._on_hud_event(HudEvent(state="idle"))
        elif key.startswith("open "):
            self._pending_job_action = None
            self.working_memory["pending_question"] = None
            self._spawn(self.handle_command(raw, source="hud"))

    async def _on_hud_cruise_adjust(self, delta: str) -> None:
        d = delta.strip().casefold()
        if d == "stop":
            await self._on_emergency_stop()
            return
        if d == "faster":
            res = await self.local_exec.execute(LocalAction(0, "cruise.speed", {"delta": 1}, "scroll faster"))
            if res.ok:
                self._play_earcon("cruise")
                await self._sync_cruise_hud()
        elif d == "slower":
            res = await self.local_exec.execute(LocalAction(0, "cruise.speed", {"delta": -1}, "scroll slower"))
            if res.ok:
                self._play_earcon("cruise")
                await self._sync_cruise_hud()
        elif d == "flip":
            self._cruise_direction = "up" if self._cruise_direction == "down" else "down"
            res = await self.local_exec.execute(
                LocalAction(0, "cruise.scroll", {"direction": self._cruise_direction}, f"keep scrolling {self._cruise_direction}")
            )
            if res.ok:
                self._play_earcon("cruise")
                await self._sync_cruise_hud()

    async def _execute_approved_confirm(self, pending: dict[str, Any]) -> tuple[bool, str, bool]:
        """Run an approved command. Returns (ok, summary, started_in_background)."""
        if pending.get("bg"):
            action = pending["action"]
            title = str(pending.get("title") or action[1])
            cmd = action[2] if action[0] == "bg" else action[1]
            app_hint = str(pending.get("app_hint") or (action[3] if action[0] == "bg" and len(action) > 3 else ""))
            try:
                await self.jobs.spawn_shell(title, cmd, app_hint=app_hint)
                return True, f"Started {title}", True
            except (RuntimeError, OSError, ValueError) as exc:
                return False, str(exc), False
        try:
            summary = await self._run_shell(pending["action"][1])
            return True, summary, False
        except (RuntimeError, OSError, ValueError) as exc:
            return False, str(exc), False

    async def _resolve_pending_confirm(self, confirm_id: str, approved: bool) -> None:
        pending = self._pending_confirm
        if not pending:
            return
        if confirm_id and pending.get("id") != confirm_id:
            return
        self._pending_confirm = None
        self.working_memory["pending_confirmation"] = None
        if time.monotonic() > pending.get("expires_at", float("inf")):
            await self._on_hud_event(
                HudEvent("error", pending.get("description", ""), "Confirmation expired", "local")
            )
            return
        await self.tts.stop()
        if not approved:
            await self._on_hud_event(HudEvent("idle"))
            self._history.append(dict(user="no", summary="Cancelled", tier="local"))
            return
        ok, summary, bg = await self._execute_approved_confirm(pending)
        if bg and ok:
            self._play_earcon("local_ok")
            await self._on_hud_event(HudEvent("idle"))
        else:
            await self._on_hud_event(
                HudEvent("done" if ok else "error", pending.get("description", ""), summary, "local")
            )
        self._history.append(dict(user="yes", summary=summary, tier="local"))

    async def _on_hud_confirm(self, confirm_id: str = "") -> None:
        self._spawn(self._resolve_pending_confirm(confirm_id, True))

    async def _on_hud_reject(self, confirm_id: str = "") -> None:
        self._spawn(self._resolve_pending_confirm(confirm_id, False))

    async def _on_hud_quit(self) -> None:
        log.info("Quit requested — shutting down Skydive daemon and HUD")
        # Also terminate the Quickshell HUD process cleanly
        hud_pid_file = PID_FILE().parent / "hud.pid"
        if hud_pid_file.is_file():
            try:
                pid = int(hud_pid_file.read_text().strip())
                if pid > 1 and b"quickshell" in Path(f"/proc/{pid}/cmdline").read_bytes().lower():
                    os.kill(pid, signal.SIGTERM)
            except Exception:
                pass
            hud_pid_file.unlink(missing_ok=True)
        self._stop_event.set()

    async def _on_emergency_stop(self) -> None:
        log.info("Emergency stop triggered")
        if self.hermes is not None:
            self.hermes.finish_run(status="stopped", summary="user emergency stop", takeovers=1)
        self._op_generation += 1
        self._pending_confirm = None
        self.working_memory.update(pending_question=None, pending_confirmation=None)
        self.local_exec.stop_cruise()
        self.context.cruise_active = False
        await self.tts.stop()
        self.voice.cancel()
        active = self._active_task
        await self.brain.interrupt()
        if active and not active.done() and active is not asyncio.current_task():
            active.cancel()
        try:
            await self.vinput.release_all()
        except Exception:
            pass
        await self._on_hud_event(HudEvent(state="idle", summary="Stopped", tier="local"))

    async def _on_voice_transcript(self, transcript: str, asr_ms: float, *, origin: str = "vad") -> None:
        text = transcript.strip()
        if not text or len(re.sub(r"[^a-zA-Z0-9]", "", text)) < 2 or _FILLER_ONLY.match(text):
            if not self._op_lock.locked() and not self._pending_confirm:
                await self._on_hud_event(HudEvent(state="idle"))
            return
        now = time.monotonic()
        is_ptt = origin == "ptt"
        self._sync_active_app()
        route_peek = self._route_text(text)
        is_skydive_ctrl = isinstance(route_peek, LocalAction) and route_peek.action in _EMERGENCY_ACTIONS
        has_wake = bool(_WAKE_WORD.search(text))
        is_urgent = bool(_URGENT_VOICE.match(text.strip(" .,!?")))
        snr_raw = getattr(self.voice, "last_utterance_snr_db", 10.0)
        snr_db = float(snr_raw) if isinstance(snr_raw, (int, float)) else 10.0

        # Filter speaker/TV/YouTube bleed before burning a screenshot or LLM turn.
        if (
            not self._pending_confirm
            and not self.working_memory.get("pending_question")
            and not is_skydive_ctrl
            and not is_urgent
            and is_likely_speaker_bleed(
                text,
                snr_db=snr_db,
                has_wake=has_wake,
                is_local_cmd=isinstance(route_peek, LocalAction),
                origin=origin,
            )
        ):
            log.info("Filtered likely speaker bleed (snr=%.1fdB): %r", snr_db, text[:80])
            if not self._op_lock.locked():
                await self._on_hud_event(HudEvent(state="idle"))
            return

        # Optional wake-word gating (off by default when user explicitly turns listening ON).
        if (
            self._handsfree
            and self._require_wake_word
            and not is_ptt
            and not self._op_lock.locked()
            and not self._pending_confirm
            and not self.working_memory.get("pending_question")
            and not is_skydive_ctrl
            and not has_wake
            and not is_urgent
            and (now - self._last_interaction_at) > _FOLLOWUP_WINDOW_S
        ):
            log.info("Hands-free ignored (no wake word): %r", text)
            await self._on_hud_event(HudEvent(state="idle"))
            return

        # While an operation is actively running, ignore ambient background speech
        # unless the user explicitly used PTT, the wake word, or an urgent stop command.
        if self._op_lock.locked() and not self._pending_confirm:
            if not (is_ptt or has_wake or is_urgent or is_skydive_ctrl):
                log.debug("Ignored background speech during active task: %r", text)
                return

        self._last_interaction_at = now
        log.info("Voice transcript (%s, %.0f ms): %r", origin, asr_ms, text)
        if self._op_lock.locked() and not self._pending_confirm:
            if not is_skydive_ctrl:
                previous = self._active_text
                active = self._active_task
                self._op_generation += 1
                await self.brain.interrupt()
                if active and not active.done():
                    active.cancel()
                    await asyncio.gather(active, return_exceptions=True)
                await self.vinput.release_all()
                text = f"User interrupted previous task ({previous}) with: {text}"
        await self.handle_command(text, asr_ms=asr_ms, source="voice")

    async def handle_command(
        self,
        transcript: str,
        *,
        asr_ms: float = 0.0,
        use_astra: bool = False,
        source: str = "text",
    ) -> ExecutionResult:
        t0 = time.perf_counter()
        self._sync_active_app()
        route = self._route_text(transcript)
        if isinstance(route, LocalAction) and route.action == "cruise.stop":
            self.local_exec.stop_cruise()
            self.context.cruise_active = False
            self._play_earcon("undo")
            await self._on_hud_event(HudEvent(state="idle", summary="Stopped scrolling", tier="local"))
            return ExecutionResult(True, "Stopped scrolling", "local", round((time.perf_counter() - t0) * 1000, 2), transcript)
        if isinstance(route, LocalAction) and route.action in _EMERGENCY_ACTIONS:
            await self._on_emergency_stop()
            if route.action == "skydive.stop":
                return ExecutionResult(True, "Stopped", "local", (time.perf_counter() - t0) * 1000, transcript)
            return await self._execute_command(transcript, asr_ms, False, source, t0, route)

        generation = self._op_generation
        async with self._op_lock:
            if generation != self._op_generation:
                return ExecutionResult(False, "Interrupted", "error", (time.perf_counter() - t0) * 1000, transcript)
            self._active_text = transcript
            self._active_task = asyncio.current_task()
            try:
                if self._pending_confirm:
                    pending = self._pending_confirm
                    if time.monotonic() > pending.get("expires_at", float("inf")):
                        self._pending_confirm = None
                        self.working_memory["pending_confirmation"] = None
                    else:
                        reply = transcript.casefold().strip(" .,!?")
                        if reply in {"yes", "confirm", "go ahead", "do it", "no", "cancel", "stop"}:
                            self._pending_confirm = None
                            self.working_memory["pending_confirmation"] = None
                            await self.tts.stop()
                            ok, summary, bg = True, "Cancelled", False
                            if reply in {"yes", "confirm", "go ahead", "do it"}:
                                ok, summary, bg = await self._execute_approved_confirm(pending)
                            if bg and ok:
                                self._play_earcon("local_ok")
                                await self._on_hud_event(HudEvent("idle"))
                            else:
                                await self._on_hud_event(
                                    HudEvent("done" if ok else "error", transcript, summary, "local")
                                )
                            self._history.append(dict(user=transcript, summary=summary, tier="local"))
                            return ExecutionResult(
                                ok, summary, "local", (time.perf_counter() - t0) * 1000, transcript
                            )
                if self._pending_job_action:
                    pja = self._pending_job_action
                    if time.monotonic() > pja.get("expires_at", 0.0):
                        self._pending_job_action = None
                        self.working_memory["pending_question"] = None
                    else:
                        reply = transcript.casefold().strip(" .,!?")
                        if reply in {"yes", "yeah", "yep", "sure", "okay", "ok", "open it", "launch it", "do it", "please"}:
                            self._pending_job_action = None
                            self.working_memory["pending_question"] = None
                            app_hint = pja.get("app_hint", "")
                            if app_hint:
                                route = self._route_text(f"open {app_hint}")
                                if not isinstance(route, LocalAction):
                                    route = EscalateAction(transcript=f"open {app_hint}", reason="launch_installed_app")
                        elif reply in {"no", "nope", "not now", "later", "dismiss"}:
                            self._pending_job_action = None
                            self.working_memory["pending_question"] = None
                            await self._on_hud_event(HudEvent("idle"))
                            return ExecutionResult(True, "Okay", "local", (time.perf_counter() - t0) * 1000, transcript)
                        else:
                            self._pending_job_action = None
                if self.working_memory["pending_question"] and not (
                    isinstance(route, LocalAction) and route.action.startswith(("jobs.", "app."))
                ):
                    route = EscalateAction(transcript=transcript, reason="question_reply")
                return await self._execute_command(transcript, asr_ms, use_astra, source, t0, route)
            finally:
                self._active_task = None
                if self._pending_handoffs:
                    self._spawn(self._flush_pending_handoffs())

    async def _execute_command(
        self, transcript: str, asr_ms: float, use_astra: bool, source: str, t0: float, route: RouteResult,
    ) -> ExecutionResult:
        tier15_meta: dict[str, Any] | None = None
        if (
            isinstance(route, EscalateAction)
            and not use_astra
            and not self.working_memory.get("pending_question")
            and getattr(self, "tier15", None) is not None
            and self.tier15._ready
        ):
            try:
                snap_t15 = await self.hypr.snapshot()
                t15 = await self.tier15.route(transcript, snap_t15, self.apps)
                if t15.action is not None:
                    route = t15.action
                    tier15_meta = {"raw": t15.raw_action, "ms": round(t15.latency_ms, 1)}
                    log.info("Tier-1.5 local hit (%.0f ms): %s -> %s", t15.latency_ms, transcript, t15.raw_action)
            except Exception as exc:
                log.debug("Tier-1.5 skipped: %s", exc)

        if isinstance(route, LocalAction) and not use_astra:
            def remember_local(result: ExecutionResult) -> None:
                self._history.append({
                    "user": transcript, "tier": "local", "summary": result.summary,
                    "actions": [[route.action, _json_safe(route.args)]] if result.ok else [],
                })

            if route.action == "skydive.stop_listening":
                self._handsfree = False
                self.voice.set_handsfree(False)
                final = ExecutionResult(True, "Listening paused", "local", round((time.perf_counter() - t0) * 1000, 2), transcript)
                await self._on_hud_event(HudEvent(state="idle", transcript=transcript, summary="Listening paused", tier="local", latency_ms=final.latency_ms))
                remember_local(final)
                return final
            if route.action == "skydive.quit":
                final = ExecutionResult(True, "Closing Skydive", "local", round((time.perf_counter() - t0) * 1000, 2), transcript)
                await self._on_hud_event(HudEvent(state="done", transcript=transcript, summary="Closing Skydive...", tier="local", latency_ms=final.latency_ms))
                asyncio.get_running_loop().call_later(0.3, lambda: asyncio.create_task(self._on_hud_quit()))
                remember_local(final)
                return final
            if route.action in ("jobs.list", "jobs.cancel", "jobs.cancel_all"):
                if route.action == "jobs.list":
                    active_jobs = self.jobs.active_jobs()
                    if not active_jobs:
                        summary = "No background tasks running."
                    else:
                        parts = []
                        for j in active_jobs:
                            pct = f" ({round(j.progress * 100)}%)" if j.progress >= 0 else ""
                            parts.append(f"{j.title}{pct}")
                        summary = "Running: " + ", ".join(parts)
                    ok_job = True
                elif route.action == "jobs.cancel_all":
                    count = await self.jobs.cancel_all()
                    summary = f"Cancelled {count} background task{'s' if count != 1 else ''}." if count else "No background tasks running."
                    ok_job = True
                else:
                    query = str(route.args.get("query", ""))
                    cancelled = await self.jobs.cancel(query)
                    if cancelled:
                        summary = f"Cancelled {cancelled.title}."
                        ok_job = True
                    else:
                        summary = f"No running task matching '{query}'." if query else "No background tasks running."
                        ok_job = False
                final = ExecutionResult(ok_job, summary, "local", round((time.perf_counter() - t0) * 1000, 2), transcript)
                remember_local(final)
                self._play_earcon("local_ok" if ok_job else "error")
                await self._on_hud_event(
                    HudEvent(
                        state="done" if ok_job else "error",
                        transcript=transcript,
                        summary=summary,
                        tier="local",
                        latency_ms=final.latency_ms,
                        accent="local" if ok_job else "error",
                        badge=f"{max(1, round(final.latency_ms))}ms ⚡" if ok_job and len(summary) <= 28 else "",
                    )
                )
                return final
            if route.action.startswith(("workspace.", "window.", "app.", "url.", "web.")):
                self._last_frame = None
            if route.action == "workspace.switch":
                self._observe_workspace((await self.hypr.snapshot()).active_workspace)
            if route.action in ("window.close_dir", "window.focus_dir", "window.swap_dir"):
                try:
                    snap_dir = await self.hypr.snapshot()
                    target_win = find_window_by_direction(
                        snap_dir, route.args["direction"], route.args.get("app_query")
                    )
                    if target_win:
                        label = {"window.close_dir": "Closing", "window.focus_dir": "Focus", "window.swap_dir": "Swap"}[route.action]
                        await self._emit_cue(OverlayCue(
                            "highlight", x=target_win.x, y=target_win.y,
                            w=target_win.width, h=target_win.height, label=label,
                        ))
                except Exception:
                    pass
            elif route.action == "window.pip":
                try:
                    snap_pip = await self.hypr.snapshot()
                    active_win = next((w for w in snap_pip.windows if w.address == snap_pip.active_window), None)
                    if active_win:
                        await self._emit_cue(OverlayCue(
                            "highlight", x=active_win.x, y=active_win.y,
                            w=active_win.width, h=active_win.height, label="PiP",
                        ))
                except Exception:
                    pass
            res = await self.local_exec.execute(route)
            if res.ok:
                self.context.remember(route)
                if route.action == "workspace.switch":
                    self._observe_workspace(route.args["workspace"])
                elif route.action == "app.open":
                    self._remember_open("app", route.args["app"])
                elif route.action == "web.open":
                    self._remember_open("url", route.args["url"])
                elif route.action == "cruise.scroll":
                    self._cruise_direction = route.args.get("direction", "down")
                    self.context.cruise_active = True
                elif route.action == "cruise.speed":
                    if route.args.get("direction"):
                        self._cruise_direction = route.args["direction"]
                    self.context.cruise_active = True
                elif route.action == "cruise.stop":
                    self.context.cruise_active = False
            total_ms = (time.perf_counter() - t0) * 1000
            final_tier = "tier1.5" if tier15_meta else "local"
            final = ExecutionResult(
                ok=res.ok,
                summary=res.summary,
                tier=final_tier,
                latency_ms=round(total_ms, 2),
                transcript=transcript,
                detail=f"asr={asr_ms:.0f}ms" if asr_ms and res.ok else res.detail,
            )
            remember_local(final)
            event_rec: dict[str, Any] = {
                "source": source,
                "transcript": transcript,
                "asr_ms": round(asr_ms, 1),
                "route": {"tier": route.tier, "action": route.action, "args": _json_safe(route.args)},
                "ok": final.ok,
                "tier": final.tier,
                "summary": final.summary,
                "latency_ms": final.latency_ms,
            }
            if tier15_meta:
                event_rec["tier15"] = tier15_meta
            record_session_event(event_rec)
            if final.ok:
                if route.action in ("cruise.scroll", "cruise.speed"):
                    self._play_earcon("cruise")
                    await self._sync_cruise_hud()
                else:
                    self._play_earcon("undo" if route.action == "skydive.undo" else "local_ok")
                    short_label = final.summary.strip().splitlines()[0][:24] if final.summary else "Done"
                    await self._on_hud_event(
                        HudEvent(
                            state="done",
                            transcript=transcript,
                            summary=short_label,
                            tier="local",
                            latency_ms=final.latency_ms,
                            accent="local",
                            badge=f"{max(1, round(final.latency_ms))}ms ⚡",
                            undoable=bool(len(self.undo)),
                        )
                    )
            else:
                self._play_earcon("error")
                await self._on_hud_event(
                    HudEvent(
                        state="error",
                        transcript=transcript,
                        summary=final.summary,
                        tier="local",
                        latency_ms=final.latency_ms,
                        accent="error",
                    )
                )
            log.info("Tier-0 local: %s (%.1f ms)", final.summary, final.latency_ms)
            return final

        assert isinstance(route, EscalateAction) or use_astra
        # Text-first when command doesn't need pixels (saves ~500-800ms); brain can still emit ["v"] anytime!
        needs_vision = bool(
            use_astra
            or (isinstance(route, EscalateAction) and route.needs_vision)
            or _VISUAL_HINT.search(transcript)
        )
        tier_name = "astra" if use_astra else "luna"
        await self._on_hud_event(
            HudEvent(
                state="thinking",
                transcript=transcript,
                summary=f"Thinking ({tier_name})…",
                tier=tier_name,
                kind="thinking",
                accent="vision" if needs_vision else "brain",
                progress=-1.0,
            )
        )

        bounds = {}
        crop = None
        monitor = None
        active_app_class = ""
        active_app_category = ""
        previous_question = self.working_memory["pending_question"]
        self.working_memory["pending_question"] = None

        async def _get_snapshot():
            nonlocal active_app_class, active_app_category
            snap = await self.hypr.snapshot()
            self._observe_workspace(snap.active_workspace)
            active_win = next((w for w in snap.windows if w.address == snap.active_window), None)
            pid = active_win.pid if active_win else None
            if active_win:
                active_app_class = active_win.app_class
                self.context.active_app = active_win.app_class
            bounds.clear()

            async def _fetch_a11y() -> str:
                if not pid:
                    return ""
                try:
                    async with asyncio.timeout(0.18):
                        elements = await self.a11y.snapshot(pid=pid)
                        bounds.update((e.id, e.bounds) for e in elements)
                        return A11yClient.compact_text(elements)
                except Exception:
                    log.debug("Accessibility snapshot unavailable", exc_info=True)
                    return ""

            async def _fetch_tabs() -> str:
                if not any("zen" in w.app_class.lower() for w in snap.windows):
                    return ""
                try:
                    async with asyncio.timeout(0.18):
                        return await asyncio.to_thread(self.browser.compact_tabs)
                except Exception:
                    log.debug("Zen tabs unavailable", exc_info=True)
                    return ""

            async def _fetch_clipboard() -> str:
                try:
                    return await self.ctx_builder.read_clipboard_preview(timeout=0.08)
                except Exception:
                    return ""

            ui, tabs, clipboard = await asyncio.gather(_fetch_a11y(), _fetch_tabs(), _fetch_clipboard())
            obs = self.ctx_builder.enrich_snapshot(
                snap.compact_text(),
                snap=snap,
                ui_elements=ui,
                browser_tabs=tabs,
                clipboard=clipboard,
                working_memory={**self.working_memory, "pending_question": previous_question},
            )
            active_app_category = str((obs.get("active_app") or {}).get("category", ""))
            return obs

        async def _capture_frame() -> CapturedFrame:
            nonlocal crop, monitor
            if crop is not None:
                self._last_frame, crop = crop, None
                return self._last_frame
            snap = await self.hypr.snapshot()
            monitor = next((m for m in snap.monitors if m.focused), snap.monitors[0] if snap.monitors else None)
            frame = await self.capturer.grab(monitor=monitor, max_width=960)
            self._last_frame = frame
            return frame

        async def _execute_step(action: list[Any]) -> str | AwaitReply:
            nonlocal crop
            kind = action[0]
            if kind == "ask":
                self.working_memory["pending_question"] = action[1]
                return AwaitReply(action[1])
            if kind == "mem":
                if self.hermes is None:
                    return "memory disabled"
                if action[1] == "user":
                    if len(action) == 3:
                        act, tgt, content, old_text = "add", "user", action[2], ""
                    elif action[2] == "patch":
                        act, tgt, old_text, content = "patch", "user", action[3], action[4]
                    elif action[2] == "remove":
                        act, tgt, old_text, content = "remove", "user", action[3], ""
                    else:
                        act, tgt, content, old_text = "add", "user", action[3], ""
                elif action[1] == "patch":
                    act, tgt, old_text, content = "patch", "memory", action[2], action[3]
                elif action[1] == "remove":
                    act, tgt, old_text, content = "remove", "memory", action[2], ""
                else:
                    act, tgt, content, old_text = "add", "memory", action[2], ""
                res = await asyncio.to_thread(
                    self.hermes.handle_memory_command,
                    action=act,
                    target=tgt,
                    content=content,
                    old_text=old_text,
                    origin="user",
                )
                return f"{res.message} ({res.usage})" if res.success else f"memory error: {res.message}"
            if kind == "history":
                rows = await asyncio.to_thread(self.browser.search_history, action[1])
                return "\n".join(f"{row['title'][:100]} — {row['url']}" for row in rows) or "No matches"
            if kind == "el":
                _, eid, op, *values = action
                rect_hint = bounds.get(eid)
                if rect_hint and min(rect_hint[2:]) > 0:
                    await self._emit_cue(OverlayCue(
                        "highlight", x=rect_hint[0], y=rect_hint[1],
                        w=rect_hint[2], h=rect_hint[3], label=op,
                    ))
                reply = await self.a11y.act(eid, op, *values)
                if reply.get("ok"):
                    return reply.get("result", "ok")
                rect = reply.get("bounds")
                if not rect and reply.get("error") in ("Unsupported action", "Action failed"):
                    rect = bounds.get(eid)
                if not rect or min(rect[2:]) <= 0:
                    raise RuntimeError(reply.get("error", "Element unavailable"))
                x, y, w, h = rect
                cx, cy = x + w / 2, y + h / 2
                await self._emit_cue(OverlayCue("click", x=cx, y=cy))
                await self.vinput.click(cx, cy)
                if op == "fill":
                    await self.vinput.key_combo("CTRL+A")
                    await self.vinput.type_text(values[0])
                return f"{op} {eid} via Wayland"
            if kind == "wait_change":
                prev_hash = self._last_frame.frame_hash if self._last_frame is not None else None
                frame = await self.capturer.wait_for_change(
                    monitor=monitor, prev_hash=prev_hash, timeout_ms=int(action[1])
                )
                crop = frame
                return "screen changed" if frame.changed else f"settled after {action[1]} ms"
            if kind == "scroll_at":
                frame = self._last_frame
                if frame is None:
                    raise RuntimeError("Request a fresh screenshot before using pointer coordinates")
                lx, ly = frame.to_logical(float(action[1]), float(action[2]))
                dy = int(action[3])
                await self._emit_cue(OverlayCue("scroll", x=lx, y=ly, label="↓" if dy > 0 else "↑"))
                await self.vinput.scroll_at(lx, ly, dy)
                return f"scrolled {dy} at ({lx:.0f},{ly:.0f})"
            if kind in ("drag", "crop"):
                frame = self._last_frame
                if frame is None:
                    raise RuntimeError("Request a fresh screenshot before using pointer coordinates")
                _, x, y, a, b = action
                left, top = frame.to_logical(x, y)
                if kind == "drag":
                    x2, y2 = frame.to_logical(a, b)
                    await self._emit_cue(OverlayCue("drag", x=left, y=top, x2=x2, y2=y2))
                    await self.vinput.drag(left, top, x2, y2)
                    return "dragged"
                right, bottom = frame.to_logical(x+a, y+b)
                await self._emit_cue(OverlayCue(
                    "crop", x=left, y=top, w=max(1, right - left), h=max(1, bottom - top), label="Inspecting"
                ))
                crop = await self.capturer.grab_crop(monitor, round(left), round(top),
                                                      round(right)-round(left), round(bottom)-round(top))
                return "Showing crop. Use crop coordinates until the next full screenshot."
            result = await _execute_basic(action)
            if kind in ("app", "url") and getattr(result, "ok", True):
                self._remember_open(kind, action[1])
            return result

        async def _execute_basic(action):
            kind = action[0]
            if kind in ("h", "app", "url"):
                self._last_frame = None
            if kind == "h":
                dispatcher = str(action[1])
                args = str(action[2]) if len(action) > 2 else ""
                if dispatcher == "closewindow" and args.startswith("address:"):
                    try:
                        snap_h = await self.hypr.snapshot()
                        addr = args[len("address:"):]
                        win = next((w for w in snap_h.windows if w.address == addr), None)
                        if win:
                            await self._emit_cue(OverlayCue(
                                "highlight", x=win.x, y=win.y, w=win.width, h=win.height, label="Closing"
                            ))
                    except Exception:
                        pass
                out = await self.hypr.dispatch_action(dispatcher, args)
                return out or "ok"
            if kind == "stop_cruise":
                self.local_exec.stop_cruise()
                self.context.cruise_active = False
                return "stopped scrolling"
            if kind == "wait":
                await asyncio.sleep(action[1] / 1000)
                return f"waited {action[1]} ms"
            if kind in ("app", "url"):
                _, query, ws = action
                if kind == "url":
                    return await self.local_exec.open_zen(query, ws)
                snap = await self.hypr.snapshot()
                q_norm = re.sub(r"[^a-z0-9]+", "", query.casefold())
                # First: if no specific workspace requested (or matching on ws), focus any already-open matching window!
                if q_norm:
                    open_matches = [
                        w for w in snap.windows
                        if (ws is None or w.workspace_id == ws)
                        and (
                            q_norm in re.sub(r"[^a-z0-9]+", "", w.app_class.casefold())
                            or q_norm in re.sub(r"[^a-z0-9]+", "", w.title.casefold())
                        )
                    ]
                    if open_matches:
                        win = open_matches[0]
                        if win.workspace_id != snap.active_workspace:
                            await self.hypr.workspace(win.workspace_id)
                        await self.hypr.focus_address(win.address)
                        return f"Focused {win.app_class} on workspace {win.workspace_id}"
                target = ws if ws is not None else snap.active_workspace
                entry = self.apps.resolve(query)
                if entry is not None:
                    args_dict = {"app": entry.desktop_id}
                    if ws is not None:
                        args_dict["workspace"] = target
                    r = await self.local_exec.execute(LocalAction(0, "app.open", args_dict, transcript))
                    if not r.ok:
                        raise RuntimeError(r.detail or r.summary)
                    return r.summary
                import shutil as _shutil
                exe_name = shlex.split(query)[0] if query.strip() else ""
                if not exe_name or not _shutil.which(exe_name):
                    # Report closest installed apps so Luna never hallucinates launching missing software
                    installed_names = sorted({a.name for a in getattr(self.apps, "entries", {}).values()})
                    from rapidfuzz import process as _rf_proc
                    closest = [m[0] for m in _rf_proc.extract(query, installed_names, limit=5)] if installed_names else []
                    hint = f" Closest installed apps: {', '.join(closest)}" if closest else ""
                    raise RuntimeError(f"'{query}' is not installed on this machine.{hint}")
                if target != snap.active_workspace:
                    await self.hypr.workspace(target)
                await self.hypr.launch_exec(query, workspace=target)
                await self.local_exec.focus_launched(Path(exe_name).name, target)
                return f"launched {query} on workspace {target}"
            if kind in ("c", "dc", "rc", "m"):
                px, py = float(action[1]), float(action[2])
                if self._last_frame is not None:
                    lx, ly = self._last_frame.to_logical(px, py)
                else:
                    raise RuntimeError("Request a fresh screenshot before using pointer coordinates")
                if kind == "m":
                    await self.vinput.move(lx, ly)
                    return f"moved to ({lx:.0f},{ly:.0f})"
                button = "right" if kind == "rc" else "left"
                count = 2 if kind == "dc" else 1
                cue_kind = {"c": "click", "dc": "double_click", "rc": "right_click"}[kind]
                await self._emit_cue(OverlayCue(cue_kind, x=lx, y=ly))
                await self.vinput.click(lx, ly, button=button, count=count)
                # Give Wayland popup context menus time to render before the next screenshot.
                if kind == "rc":
                    await asyncio.sleep(0.14)
                return f"clicked {button}x{count} at ({lx:.0f},{ly:.0f})"
            if kind == "t":
                await self.vinput.type_text(str(action[1]))
                return "typed"
            if kind == "paste":
                await self.vinput.paste_text(str(action[1]), terminal=active_app_category == "terminal")
                return "pasted"
            if kind == "k":
                await self.vinput.key_combo(str(action[1]))
                return f"key {action[1]}"
            if kind == "s":
                await self.vinput.scroll(int(action[1]))
                return f"scrolled {action[1]}"
            if kind == "bg":
                _, title, target, *rest = action
                app_hint = str(rest[0]) if rest else ""
                cmd = target if isinstance(target, str) else shlex.join(target)
                if _DESTRUCTIVE.search(cmd.replace("'", "").replace('"', "")):
                    confirm_id = uuid.uuid4().hex[:12]
                    self._pending_confirm = {
                        "id": confirm_id,
                        "action": action,
                        "description": cmd,
                        "bg": True,
                        "title": title,
                        "app_hint": app_hint,
                        "expires_at": time.monotonic() + 30.0,
                    }
                    self.working_memory["pending_confirmation"] = cmd
                    return AwaitReply(f"Run {title} in the background? Say yes to proceed or no to cancel.")
                job = await self.jobs.spawn_shell(title, target, app_hint=app_hint)
                return f"Started background task '{job.title}' ({job.id[:8]})"
            if kind == "spawn":
                _, title, goal = action

                async def _subagent_runner(sub_goal: str, report_progress):
                    async def _sub_snap():
                        snap_s = await self.hypr.snapshot()
                        return self.ctx_builder.enrich_snapshot(
                            snap_s.compact_text(),
                            snap=snap_s,
                            working_memory=self.jobs.context_summary(),
                        )

                    async def _sub_step(sub_action: list[Any]):
                        sub_kind = sub_action[0]
                        if sub_kind == "sh":
                            sub_target = sub_action[1]
                            sub_cmd = sub_target if isinstance(sub_target, str) else shlex.join(sub_target)
                            if _DESTRUCTIVE.search(sub_cmd.replace("'", "").replace('"', "")):
                                raise RuntimeError("Destructive command not allowed inside background sub-agent")
                            argv = ["bash", "-lc", sub_target] if isinstance(sub_target, str) else sub_target
                            proc = await asyncio.create_subprocess_exec(
                                *argv, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE,
                                start_new_session=True,
                            )
                            out, err = await asyncio.wait_for(proc.communicate(), timeout=30.0)
                            if proc.returncode:
                                raise RuntimeError((err or out).decode("utf-8", "replace").strip()[:300])
                            return (out or err or b"ok").decode("utf-8", "replace").strip()[:500]
                        if sub_kind == "history":
                            rows = await asyncio.to_thread(self.browser.search_history, sub_action[1])
                            return "\n".join(f"{r['title'][:100]} — {r['url']}" for r in rows) or "No matches"
                        if sub_kind == "wait":
                            await asyncio.sleep(sub_action[1] / 1000)
                            return f"waited {sub_action[1]} ms"
                        raise RuntimeError(f"Sub-agent cannot perform foreground action '{sub_kind}'")

                    return await self.brain.run_subagent(
                        sub_goal,
                        _sub_snap,
                        _sub_step,
                        on_progress=report_progress,
                        max_steps=12,
                    )

                job = await self.jobs.spawn_agent(title, goal, runner=_subagent_runner)
                return f"Spawned sub-agent '{job.title}' ({job.id[:8]})"
            if kind == "sh":
                target = action[1]
                cmd = target if isinstance(target, str) else shlex.join(target)
                if _DESTRUCTIVE.search(cmd.replace("'", "").replace('"', "")):
                    confirm_id = uuid.uuid4().hex[:12]
                    self._pending_confirm = {
                        "id": confirm_id,
                        "action": action,
                        "description": cmd,
                        "expires_at": time.monotonic() + 30.0,
                    }
                    self.working_memory["pending_confirmation"] = cmd
                    return AwaitReply(f"Run this command? Say yes to proceed or no to cancel.")
                return await self._run_shell(target)
            raise RuntimeError(f"unknown step {kind}")

        captured_trace: list[dict[str, Any]] = []

        def _save_trace(t: list[dict[str, Any]]) -> None:
            captured_trace.extend(t)

        persistent_context: dict[str, Any] | None = None
        if self.hermes is not None:
            self.hermes.start_run(
                transcript,
                mode="astra" if use_astra else "luna",
                app=active_app_class or self.context.active_app or "",
                platform="linux",
                origin="user",
            )
            persistent_context = {
                "memory": self.hermes.prompt_memory_block_raw(),
                "recalled_runs": self.hermes.prompt_recall_block(),
            }
        try:
            res = await self.brain.run_task(
                transcript,
                _get_snapshot,
                _capture_frame,
                _execute_step,
                needs_vision=needs_vision,
                use_astra=use_astra,
                history=list(self._history),
                persistent_context=persistent_context,
                on_hud=self._on_hud_event,
                on_trace=_save_trace,
                max_steps=32,
            )
        except BaseException:
            if self.hermes is not None:
                self.hermes.finish_run(
                    status="interrupted",
                    summary="cancelled",
                    takeovers=1,
                    turns=len(captured_trace),
                    app=active_app_class or self.context.active_app or "",
                )
            raise
        actions = [
            outcome["action"] for turn in captured_trace for outcome in turn["outcomes"]
            if outcome["ok"]
        ]
        if self.hermes is not None:
            def _safe_act(a: list[Any]) -> str:
                op = str(a[0]) if a else ""
                if op in ("t", "paste") and len(a) > 1:
                    return f'{op} ({len(str(a[1]))} chars)'
                if op == "mem":
                    return f"mem {a[1] if len(a) > 1 else 'add'}"
                return json.dumps(a, ensure_ascii=False)[:120]

            for t_idx, turn in enumerate(captured_trace, 1):
                ok_acts = [_safe_act(o["action"]) for o in turn.get("outcomes", []) if o.get("ok")]
                bad_acts = [
                    f"{_safe_act(o['action'])} (error: {str(o.get('result', ''))[:80]})"
                    for o in turn.get("outcomes", [])
                    if not o.get("ok")
                ]
                self.hermes.record_turn(
                    t_idx,
                    actions=ok_acts,
                    refusals=bad_acts,
                    app=active_app_class or self.context.active_app or "",
                )
            self.hermes.finish_run(
                status="done" if res.ok else "error",
                summary=res.summary or "",
                error="" if res.ok else (res.detail or res.summary or "failed"),
                turns=len(captured_trace),
                commands=len(actions),
                app=active_app_class or self.context.active_app or "",
            )
        if res.ok and actions and not use_astra and not self._pending_confirm and not self.working_memory.get("pending_question"):
            self.context.skill_cache.record(transcript, active_app_class or self.context.active_app, actions)
        if res.summary:
            self._last_summary = res.summary
        self._history.append({
            "user": transcript, "tier": res.tier, "actions": actions, "summary": res.summary,
        })
        record_session_event(
            {
                "source": source,
                "transcript": transcript,
                "asr_ms": round(asr_ms, 1),
                "route": {
                    "tier": 2,
                    "reason": route.reason if isinstance(route, EscalateAction) else "forced_astra",
                    "needs_vision": needs_vision,
                },
                "ok": res.ok,
                "tier": res.tier,
                "summary": res.summary,
                "latency_ms": round(res.latency_ms, 1),
                "trace": captured_trace,
            }
        )
        if res.ok and not res.summary.strip():
            # Silent completion: subtle chime + calm collapse
            if actions:
                self._play_earcon("done")
            await self._on_hud_event(HudEvent(state="idle"))
        else:
            confirm_cmd = self._pending_confirm["description"] if self._pending_confirm else ""
            confirm_id = self._pending_confirm.get("id", "") if self._pending_confirm else ""
            self._play_earcon("done" if res.ok else "error")
            chips = ()
            if res.ok and not confirm_cmd:
                chips = ("Undo", "Again") if len(self.undo) else ("Again",)
            await self._on_hud_event(
                HudEvent(
                    state="done" if res.ok else "error",
                    transcript=transcript,
                    summary=res.summary,
                    tier=res.tier,
                    latency_ms=round(res.latency_ms, 1),
                    command=confirm_cmd,
                    kind="confirm" if confirm_cmd else "",
                    confirm_id=confirm_id,
                    accent="brain" if res.ok else "error",
                    badge=f"{res.latency_ms / 1000:.1f}s" if res.ok and not confirm_cmd and len(res.summary) <= 28 else "",
                    undoable=bool(len(self.undo)),
                    chips=chips,
                    progress=1.0 if res.ok and not confirm_cmd else -1.0,
                )
            )
        if self._pending_confirm:
            # Discard commands queued before the confirmation reached the HUD.
            self._op_generation += 1
        if self.tts.enabled:
            self._spawn(self.tts.speak(res.summary, on_speaking=self.voice.set_tts_active))
        log.info("Tier-2 %s: %s (%.0f ms)", res.tier, res.summary, res.latency_ms)
        return res

    async def _run_shell(self, target):
        argv = ["bash", "-lc", target] if isinstance(target, str) else target
        cmd_preview = (target if isinstance(target, str) else shlex.join(target)).strip().splitlines()[0][:72]
        await self._on_hud_event(
            HudEvent(
                state="acting",
                transcript=self._active_text or cmd_preview,
                summary="Running command",
                tier="local",
                command=cmd_preview,
                kind="command",
                progress=-1.0,
            )
        )
        proc = await asyncio.create_subprocess_exec(
            *argv,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
            start_new_session=True,
        )
        try:
            out, err = await asyncio.wait_for(proc.communicate(), timeout=15.0)
        except (TimeoutError, asyncio.CancelledError) as exc:
            try:
                os.killpg(proc.pid, signal.SIGKILL)
            except ProcessLookupError:
                pass
            await proc.wait()
            if isinstance(exc, asyncio.CancelledError):
                raise
            raise RuntimeError("command timed out") from exc
        if proc.returncode:
            reason = (err or out).decode("utf-8", "replace").strip()[:300]
            raise RuntimeError(f"command exited with {proc.returncode}: {reason}")
        return (out or err or b"ok").decode("utf-8", "replace").strip()[:300]

    async def _handle_ctl_client(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        try:
            raw = await asyncio.wait_for(reader.readline(), timeout=2.0)
            if not raw:
                return
            req = json.loads(raw.decode("utf-8"))
            cmd = str(req.get("cmd", "")).strip().lower()
            resp: dict[str, Any] = {"ok": True}

            if cmd == "down":
                self.voice.ptt_down()
                resp["state"] = "listening"
            elif cmd == "up":
                self.voice.ptt_up()
                resp["state"] = "transcribing"
            elif cmd == "toggle":
                self.voice.toggle()
                resp["state"] = "toggled"
            elif cmd == "cancel":
                await self._on_emergency_stop()
                resp["state"] = "stopped"
            elif cmd == "handsfree":
                val = bool(req.get("enabled", not self._handsfree))
                self._handsfree = val
                self.voice.set_handsfree(val)
                resp["handsfree"] = val
                await self._on_hud_event(
                    HudEvent(
                        state="idle",
                        summary=f"Hands-free {'ON' if val else 'OFF'}",
                        tier="local",
                    )
                )
            elif cmd == "tts":
                self.tts.enabled = bool(req["enabled"])
                if not self.tts.enabled:
                    await self.tts.stop()
                resp["tts"] = self.tts.enabled
            elif cmd == "earcons":
                self.earcons.enabled = bool(req.get("enabled", not self.earcons.enabled))
                resp["earcons"] = self.earcons.enabled
            elif cmd == "input":
                await self.hud.broadcast_ui("open_input")
                resp["input"] = True
            elif cmd == "undo":
                res = await self.handle_command("undo", source="ctl")
                resp = {
                    "ok": res.ok,
                    "summary": res.summary,
                    "tier": res.tier,
                    "latency_ms": res.latency_ms,
                }
            elif cmd == "jobs":
                resp = {
                    "ok": True,
                    **self.jobs.context_summary(),
                }
            elif cmd == "cancel_job":
                query = str(req.get("query", req.get("job_id", "")))
                cancelled = await self.jobs.cancel(query)
                resp = {
                    "ok": cancelled is not None,
                    "cancelled": cancelled.to_hud_dict() if cancelled else None,
                }
            elif cmd == "mute":
                val = bool(req.get("enabled", not self._muted))
                self._muted = val
                self.voice.set_muted(val)
                resp["muted"] = val
            elif cmd == "text":
                text = str(req.get("text", "")).strip()
                use_astra = bool(req.get("astra", False))
                res = await self.handle_command(text, use_astra=use_astra, source="text")
                resp = {
                    "ok": res.ok,
                    "summary": res.summary,
                    "tier": res.tier,
                    "latency_ms": res.latency_ms,
                    "transcript": res.transcript,
                }
            elif cmd == "status":
                snap = await self.hypr.snapshot()
                resp = {
                    "ok": True,
                    "pid": os.getpid(),
                    "accounts": [w.account_name for w in self.brain.workers],
                    "uptime_s": round(time.time() - self._started_at, 1),
                    "handsfree": self._handsfree,
                    "muted": self._muted,
                    "tts": self.tts.enabled,
                    "earcons": self.earcons.enabled,
                    "undo_depth": len(self.undo),
                    "active_jobs": [j.to_hud_dict() for j in self.jobs.active_jobs()],
                    "voice_ready": self.voice.ready,
                    "mic_available": self.voice.mic_available,
                    "active_workspace": snap.active_workspace,
                    "windows": len(snap.windows),
                    "sessions_dir": str(sessions_dir()),
                }
            elif cmd == "stop":
                resp["stopping"] = True
                asyncio.get_running_loop().call_soon(self._stop_event.set)
            else:
                resp = {"ok": False, "error": f"unknown cmd: {cmd}"}

            writer.write((json.dumps(resp) + "\n").encode("utf-8"))
            await writer.drain()
        except Exception as exc:
            try:
                writer.write((json.dumps({"ok": False, "error": str(exc)}) + "\n").encode("utf-8"))
                await writer.drain()
            except Exception:
                pass
        finally:
            writer.close()
            try:
                await writer.wait_closed()
            except Exception:
                pass


def main() -> int:
    logging.basicConfig(
        level=os.environ.get("SKYDIVE_LOG_LEVEL", "INFO"),
        format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
    )
    enable_mic = "--no-mic" not in sys.argv
    enable_brain = "--no-brain" not in sys.argv

    async def _run() -> None:
        daemon = SkydiveDaemon(enable_mic=enable_mic, enable_brain=enable_brain)
        loop = asyncio.get_running_loop()
        for sig in (signal.SIGINT, signal.SIGTERM):
            loop.add_signal_handler(sig, lambda: asyncio.create_task(daemon.stop()))
        await daemon.start()
        try:
            await daemon.wait_forever()
        finally:
            await daemon.stop()

    asyncio.run(_run())
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
