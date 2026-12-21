"""Skydive Linux unified asyncio daemon: Voice + Tier-0 Hyprland + Vision/Input + Codex Brain + HUD + Session Recorder."""

from __future__ import annotations

import asyncio
from collections import deque
from dataclasses import replace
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

_FILLER_ONLY = re.compile(r"^(?:uh+|um+|hm+|ah+|er+|mm+|oh+|okay|ok)[.,!? ]*$", re.I)
_WAKE_WORD = re.compile(r"\b(?:sky\s*dive|sky\s*drive|skydrive|skydev|kydive|scydive|hey\s+sky)\b", re.I)
_URGENT_VOICE = re.compile(
    r"^(?:stop|cancel|abort|never\s*mind|(?:stop|pause)\s+listening|(?:close|quit|exit|shut\s*down)\s+(?:sky\s*dive|skydev|yourself))$",
    re.I,
)
_FOLLOWUP_WINDOW_S = 12.0

from skydive.brain.codex_pool import AwaitReply, CodexBrainPool
from skydive.hud.server import HudServer
from skydive.hypr.actions import LocalExecutor
from skydive.hypr.apps import AppIndex
from skydive.hypr.ipc import HyprClient
from skydive.protocol import (
    CTL_SOCK,
    EscalateAction,
    ExecutionResult,
    HudAudioEvent,
    HudEvent,
    LocalAction,
    PID_FILE,
    RouteResult,
)
from skydive.router.parser import CommandRouter
from skydive.vision.a11y import A11yClient
from skydive.vision.browser import ZenInspector
from skydive.voice.tts import LocalTts
from skydive.vision.capture import CapturedFrame, ScreenCapturer
from skydive.vision.input import WaylandInput
from skydive.voice.engine import VoiceEngine

log = logging.getLogger("skydive")


_DESTRUCTIVE = re.compile(
    r"\b(?:sudo|mkfs|shutdown|reboot|poweroff)\b|\bdd\s+if=|\bkill\s+-9\b|"
    r"\brm\s+(?=[^;&|\n]*-[a-z]*r)(?=[^;&|\n]*-[a-z]*f)|"
    r"\bgit\s+(?:push\b[^;&|\n]*\s(?:--force|-f)\b|reset\b[^;&|\n]*\s--hard\b)", re.I,
)


def sessions_dir() -> Path:
    d = Path.home() / ".local" / "share" / "skydive" / "sessions"
    d.mkdir(parents=True, exist_ok=True)
    return d


def record_session_event(entry: dict[str, Any]) -> None:
    """Append a structured JSONL session record for debugging and analysis."""
    try:
        day = datetime.now().strftime("%Y-%m-%d")
        path = sessions_dir() / f"{day}.jsonl"
        entry.setdefault("ts", datetime.now(timezone.utc).isoformat())
        with path.open("a", encoding="utf-8") as f:
            f.write(json.dumps(entry, ensure_ascii=False) + "\n")
    except Exception as exc:
        log.warning("Failed to record session entry: %s", exc)


class SkydiveDaemon:
    def __init__(self, *, enable_mic: bool = True, enable_brain: bool = True) -> None:
        self.enable_mic = enable_mic
        self.enable_brain = enable_brain

        self.hypr = HyprClient()
        self.apps = AppIndex()
        self.router = CommandRouter(self.apps)
        self.local_exec = LocalExecutor(self.hypr, self.apps)
        self.capturer = ScreenCapturer()
        self.vinput = WaylandInput()
        self.brain = CodexBrainPool()
        self.hud = HudServer(
            on_stop=self._on_emergency_stop,
            on_quit=self._on_hud_quit,
            on_toggle_handsfree=self._on_hud_toggle_handsfree,
            on_toggle_ptt=self._on_hud_toggle_ptt,
            on_confirm=self._on_hud_confirm,
            on_reject=self._on_hud_reject,
        )
        self.a11y = A11yClient()
        self.browser = ZenInspector()
        self.tts = LocalTts(enabled=False)
        self._background = set()
        self._active_text = ""
        self._pending_confirm = None
        self._workspace = None
        self._hud_revision = 0
        self._hud_state = "idle"
        self._hud_capture_id = 0
        self.working_memory = dict(previous_workspace=None, last_apps=[], last_urls=[],
                                   pending_question=None, pending_confirmation=None)
        self.voice = VoiceEngine(
            on_barge_in=self._on_barge_in,
            on_transcript=self._on_voice_transcript,
            on_hud=self._on_hud_event,
            on_audio=self._on_hud_audio,
            on_partial=self._on_voice_partial,
            start_mic=enable_mic,
        )

        self._ctl_server: asyncio.AbstractServer | None = None
        self._stop_event = asyncio.Event()
        self._last_frame: CapturedFrame | None = None
        self._op_lock = asyncio.Lock()
        self._op_generation = 0
        self._active_task: asyncio.Task[Any] | None = None
        self._history: deque[dict[str, Any]] = deque(maxlen=8)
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
        if self._active_task and not self._active_task.done():
            self._active_task.cancel()
        if self._ctl_server:
            self._ctl_server.close()
            await self._ctl_server.wait_closed()
        await self.tts.stop()
        for task in self._background:
            task.cancel()
        await asyncio.gather(*self._background, return_exceptions=True)
        await self.a11y.stop()
        CTL_SOCK().unlink(missing_ok=True)
        PID_FILE().unlink(missing_ok=True)
        await asyncio.gather(
            self.voice.stop(),
            self.brain.stop(),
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
        armed = self._handsfree and self.voice.ready and self.voice.mic_available and not self.voice.muted
        event = replace(event, handsfree=armed, revision=self._hud_revision)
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

    async def _on_hud_toggle_ptt(self) -> None:
        self.voice.toggle_once()

    async def _on_hud_toggle_handsfree(self) -> None:
        self._handsfree = not self._handsfree
        self.voice.set_handsfree(self._handsfree)
        await self._on_hud_event(
            HudEvent(
                state="idle",
                summary=f"Hands-free {'ON' if self._handsfree else 'OFF'}",
                tier="local",
            )
        )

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
        ok = True
        try:
            summary = await self._run_shell(pending["action"][1])
        except (RuntimeError, OSError, ValueError) as exc:
            ok, summary = False, str(exc)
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
        self._op_generation += 1
        self._pending_confirm = None
        self.working_memory.update(pending_question=None, pending_confirmation=None)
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
        route_peek = self.router.route(text)
        is_skydive_ctrl = isinstance(route_peek, LocalAction) and route_peek.action.startswith("skydive.")
        has_wake = bool(_WAKE_WORD.search(text))
        is_urgent = bool(_URGENT_VOICE.match(text.strip(" .,!?")))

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
        route = self.router.route(transcript)
        if isinstance(route, LocalAction) and route.action.startswith("skydive."):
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
                            ok, summary = True, "Cancelled"
                            if reply in {"yes", "confirm", "go ahead", "do it"}:
                                try:
                                    summary = await self._run_shell(pending["action"][1])
                                except (RuntimeError, OSError, ValueError) as exc:
                                    ok, summary = False, str(exc)
                            await self._on_hud_event(
                                HudEvent("done" if ok else "error", transcript, summary, "local")
                            )
                            self._history.append(dict(user=transcript, summary=summary, tier="local"))
                            return ExecutionResult(
                                ok, summary, "local", (time.perf_counter() - t0) * 1000, transcript
                            )
                if self.working_memory["pending_question"]:
                    route = EscalateAction(transcript=transcript, reason="question_reply")
                return await self._execute_command(transcript, asr_ms, use_astra, source, t0, route)
            finally:
                self._active_task = None

    async def _execute_command(
        self, transcript: str, asr_ms: float, use_astra: bool, source: str, t0: float, route: RouteResult,
    ) -> ExecutionResult:

        if isinstance(route, LocalAction) and not use_astra:
            def remember_local(result: ExecutionResult) -> None:
                self._history.append({
                    "user": transcript, "tier": "local", "summary": result.summary,
                    "actions": [[route.action, route.args]] if result.ok else [],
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
            if route.action.startswith(("workspace.", "window.", "app.", "url.", "web.")):
                self._last_frame = None
            if route.action == "workspace.switch":
                self._observe_workspace((await self.hypr.snapshot()).active_workspace)
            res = await self.local_exec.execute(route)
            if res.ok:
                if route.action == "workspace.switch":
                    self._observe_workspace(route.args["workspace"])
                elif route.action == "app.open":
                    self._remember_open("app", route.args["app"])
                elif route.action == "web.open":
                    self._remember_open("url", route.args["url"])
            total_ms = (time.perf_counter() - t0) * 1000
            final = ExecutionResult(
                ok=res.ok,
                summary=res.summary,
                tier="local",
                latency_ms=round(total_ms, 2),
                transcript=transcript,
                detail=f"asr={asr_ms:.0f}ms" if asr_ms and res.ok else res.detail,
            )
            remember_local(final)
            record_session_event(
                {
                    "source": source,
                    "transcript": transcript,
                    "asr_ms": round(asr_ms, 1),
                    "route": {"tier": route.tier, "action": route.action, "args": route.args},
                    "ok": final.ok,
                    "tier": final.tier,
                    "summary": final.summary,
                    "latency_ms": final.latency_ms,
                }
            )
            if final.ok:
                # Routine local actions succeed quietly without a distracting popup box
                await self._on_hud_event(HudEvent(state="idle"))
            else:
                await self._on_hud_event(
                    HudEvent(
                        state="error",
                        transcript=transcript,
                        summary=final.summary,
                        tier="local",
                        latency_ms=final.latency_ms,
                    )
                )
            log.info("Tier-0 local: %s (%.1f ms)", final.summary, final.latency_ms)
            return final

        assert isinstance(route, EscalateAction) or use_astra
        # Always include a fresh 23ms screenshot on Tier-2 turns so Terra/Astra always has visual context!
        needs_vision = True
        tier_name = "astra" if use_astra else "terra"
        await self._on_hud_event(
            HudEvent(
                state="thinking",
                transcript=transcript,
                summary=f"Thinking ({tier_name})…",
                tier=tier_name,
                kind="thinking",
                progress=-1.0,
            )
        )

        bounds = {}
        crop = None
        monitor = None
        previous_question = self.working_memory["pending_question"]
        self.working_memory["pending_question"] = None

        async def _get_snapshot():
            snap = await self.hypr.snapshot()
            self._observe_workspace(snap.active_workspace)
            pid = next((w.pid for w in snap.windows if w.address == snap.active_window), None)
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

            ui, tabs = await asyncio.gather(_fetch_a11y(), _fetch_tabs())
            return dict(desktop=snap.compact_text(), ui_elements=ui, browser_tabs=tabs,
                        working_memory={**self.working_memory, "pending_question": previous_question})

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
            if kind == "history":
                rows = await asyncio.to_thread(self.browser.search_history, action[1])
                return "\n".join(f"{row['title'][:100]} — {row['url']}" for row in rows) or "No matches"
            if kind == "el":
                _, eid, op, *values = action
                reply = await self.a11y.act(eid, op, *values)
                if reply.get("ok"):
                    return reply.get("result", "ok")
                rect = reply.get("bounds")
                if not rect and reply.get("error") in ("Unsupported action", "Action failed"):
                    rect = bounds.get(eid)
                if not rect or min(rect[2:]) <= 0:
                    raise RuntimeError(reply.get("error", "Element unavailable"))
                x, y, w, h = rect
                await self.vinput.click(x + w/2, y + h/2)
                if op == "fill":
                    await self.vinput.key_combo("CTRL+A")
                    await self.vinput.type_text(values[0])
                return f"{op} {eid} via Wayland"
            if kind in ("drag", "crop"):
                frame = self._last_frame
                if frame is None:
                    raise RuntimeError("Request a fresh screenshot before using pointer coordinates")
                _, x, y, a, b = action
                left, top = frame.to_logical(x, y)
                if kind == "drag":
                    await self.vinput.drag(left, top, *frame.to_logical(a, b))
                    return "dragged"
                right, bottom = frame.to_logical(x+a, y+b)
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
                out = await self.hypr.dispatch_action(dispatcher, args)
                return out or "ok"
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
                    if not r.summary.startswith("Focused "):
                        await self.local_exec.focus_launched(entry.wm_class, target)
                    return r.summary
                import shutil as _shutil
                exe_name = shlex.split(query)[0] if query.strip() else ""
                if not exe_name or not _shutil.which(exe_name):
                    # Report closest installed apps so Terra never hallucinates launching missing software
                    installed_names = sorted({a.name for a in getattr(self.apps, "_by_id", {}).values()})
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
                await self.vinput.click(lx, ly, button=button, count=count)
                # Give Wayland popup context menus time to render before the next screenshot.
                if kind == "rc":
                    await asyncio.sleep(0.14)
                return f"clicked {button}x{count} at ({lx:.0f},{ly:.0f})"
            if kind == "t":
                await self.vinput.type_text(str(action[1]))
                return "typed"
            if kind == "k":
                await self.vinput.key_combo(str(action[1]))
                return f"key {action[1]}"
            if kind == "s":
                await self.vinput.scroll(int(action[1]))
                return f"scrolled {action[1]}"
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

        res = await self.brain.run_task(
            transcript,
            _get_snapshot,
            _capture_frame,
            _execute_step,
            needs_vision=needs_vision,
            use_astra=use_astra,
            history=list(self._history),
            on_hud=self._on_hud_event,
            on_trace=_save_trace,
            max_steps=12,
        )
        actions = [
            outcome["action"] for turn in captured_trace for outcome in turn["outcomes"]
            if outcome["ok"]
        ]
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
            # Silent completion: collapse calmly without distracting popup
            await self._on_hud_event(HudEvent(state="idle"))
        else:
            confirm_cmd = self._pending_confirm["description"] if self._pending_confirm else ""
            confirm_id = self._pending_confirm.get("id", "") if self._pending_confirm else ""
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
