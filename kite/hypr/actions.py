"""Execute local intents without passing voice text to a shell."""

import asyncio
import re
import shlex
import shutil
from time import monotonic, perf_counter
from urllib.parse import urlencode, urlsplit

from kite.hypr.apps import AppIndex
from kite.hypr.ipc import HyprClient, find_window_by_direction
from kite.protocol import DesktopSnapshot, ExecutionResult, LocalAction, WindowInfo
from kite.router.context import UndoManager, safe_recipe
from kite.vision.input import _combo_args

_KEYS = {
    "tab.close": "CTRL+W", "tab.reopen": "CTRL+SHIFT+T", "tab.new": "CTRL+T",
    "tab.next": "CTRL+Tab", "tab.prev": "CTRL+SHIFT+Tab",
    "browser.back": "ALT+Left", "browser.forward": "ALT+Right", "browser.reload": "CTRL+R",
    "browser.address": "CTRL+L", "browser.find": "CTRL+F", "media.mute_tab": "M",
}
_SINK = "@DEFAULT_AUDIO_SINK@"


def _active(snap: DesktopSnapshot) -> WindowInfo:
    window = next((w for w in snap.windows if w.address == snap.active_window), None)
    if not window:
        raise ValueError("No active window")
    return window


async def _run(*argv: str):
    proc = await asyncio.create_subprocess_exec(
        *argv, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE
    )
    try:
        async with asyncio.timeout(5):
            stdout, stderr = await proc.communicate()
    finally:
        if proc.returncode is None:
            proc.kill()
            await proc.wait()
    if proc.returncode:
        raise RuntimeError(stderr.decode(errors="replace").strip() or f"{argv[0]} exited with {proc.returncode}")
    return stdout.decode(errors="replace").strip()


_CRUISE_SPEEDS = (0.5, 1.0, 2.0, 3.5, 5.5, 8.0)


class LocalExecutor:
    def __init__(self, hypr: HyprClient, apps: AppIndex, vinput=None, undo: UndoManager | None = None):
        self.hypr = hypr
        self.apps = apps
        self.vinput = vinput
        self.undo = undo
        self._last: LocalAction | None = None
        self._last_at = 0.0
        self._cruise: asyncio.Task | None = None
        self._cruise_dir = 1
        self._speed_idx = 1
        self._speed = 1.0

    async def execute(self, action: LocalAction) -> ExecutionResult:
        start = perf_counter()
        try:
            summary = await self._execute(action)
        except FileNotFoundError as exc:
            message = f"{exc.filename or str(exc) or action.action} is not installed"
            return ExecutionResult(False, message, "error", (perf_counter() - start) * 1000,
                                   action.raw_transcript, message)
        except (OSError, ValueError, RuntimeError, KeyError, TypeError) as exc:
            return ExecutionResult(False, f"Failed {action.action}", "error",
                                   (perf_counter() - start) * 1000, action.raw_transcript,
                                   str(exc) or type(exc).__name__)
        if not action.action.startswith("kite."):
            self._last, self._last_at = action, monotonic()
        return ExecutionResult(True, summary, "local", (perf_counter() - start) * 1000, action.raw_transcript)

    async def focus_launched(self, wm_class: str, target: int) -> None:
        snap = await self.hypr.snapshot()
        window = next((w for w in snap.windows if w.workspace_id == target
                       and w.app_class.casefold() == wm_class.casefold()), None)
        if not window:
            wait_fn = getattr(self.hypr, "wait_for_window", None)
            if callable(wait_fn):
                window = await wait_fn(wm_class, workspace=target)
            else:
                try:
                    async with asyncio.timeout(2.0):
                        while window is None:
                            await asyncio.sleep(0.05)
                            snap = await self.hypr.snapshot()
                            window = next((w for w in snap.windows if w.workspace_id == target
                                           and w.app_class.casefold() == wm_class.casefold()), None)
                except TimeoutError:
                    window = None
        if not window:
            raise RuntimeError(f"Could not focus {wm_class} on workspace {target} within 2 seconds")
        await self.hypr.focus_address(window.address)

    async def open_zen(self, url: str, workspace: int | None, *, new_window: bool = False) -> str:
        if not shutil.which("zen-browser"):
            raise FileNotFoundError(2, "zen-browser is not installed", "zen-browser")
        snap = await self.hypr.snapshot()
        windows = [w for w in snap.windows if w.app_class.casefold() == "zen"]
        main = [w for w in windows if "little zen" not in w.title.casefold()] or windows
        if new_window:
            target = workspace if workspace is not None else snap.active_workspace
            if target != snap.active_workspace:
                await self.hypr.workspace(target)
            await self.hypr.launch_exec(shlex.join(["zen-browser", "--new-window", url]), workspace=target)
            await self.focus_launched("zen", target)
            return f"Opened URL in new Zen window on workspace {target}"

        # Always reuse the single existing Zen browser window unless explicitly asked for a separate window.
        existing = (
            next((w for w in main if w.address == snap.active_window), None)
            or (next((w for w in main if w.workspace_id == workspace), None) if workspace is not None else None)
            or next((w for w in main if w.workspace_id == snap.active_workspace), None)
            or (main[0] if main else None)
        )
        if existing is not None:
            target = existing.workspace_id
            switched_ws = target != snap.active_workspace
            already_focused = existing.address == snap.active_window and not switched_ws
            if switched_ws:
                await self.hypr.workspace(target)
            await self.hypr.focus_address(existing.address)
            if self.vinput is not None:
                # Open the tab directly inside the focused main Zen window so Zen 1.28+'s
                # external-URL "Little Zen" routing cannot hijack CLI --new-tab calls.
                if not already_focused:
                    await asyncio.sleep(0.10 if switched_ws else 0.05)
                await self.vinput.key_combo("CTRL+T")
                await asyncio.sleep(0.08)
                await self.vinput.type_text(url)
                await self.vinput.key_combo("Return")
                return f"Opened tab in Zen on workspace {target}"
            await self.hypr.launch_exec(shlex.join(["zen-browser", "--new-tab", url]), workspace=target)
            return f"Opened tab in Zen on workspace {target}"

        target = workspace if workspace is not None else snap.active_workspace
        if target != snap.active_workspace:
            await self.hypr.workspace(target)
        await self.hypr.launch_exec(shlex.join(["zen-browser", "--new-tab", url]), workspace=target)
        await self.focus_launched("zen", target)
        return f"Sent URL to Zen on workspace {target}"

    async def _app(self, action: LocalAction) -> str:
        app = self.apps.resolve(action.args["app"])
        if app is None:
            raise ValueError("Application not installed")
        desktop = await self.hypr.snapshot()
        workspace = action.args.get("workspace")
        current_only = bool(action.args.get("current_workspace"))
        want_new_window = bool(action.args.get("new_window"))
        target = workspace if workspace is not None else desktop.active_workspace
        matches = [w for w in desktop.windows if w.app_class.casefold() == app.wm_class.casefold()]
        is_zen = app.desktop_id == "zen.desktop" or app.wm_class.casefold() == "zen"
        if is_zen:
            matches = [w for w in matches if "little zen" not in w.title.casefold()] or matches
        candidates = [w for w in matches if w.workspace_id == target]
        if not want_new_window and not candidates and (is_zen or (workspace is None and not current_only)):
            candidates = matches
        if candidates and not want_new_window:
            window = next((w for w in candidates if w.address == desktop.active_window), candidates[0])
            if window.workspace_id != desktop.active_workspace:
                await self.hypr.workspace(window.workspace_id)
            await self.hypr.focus_address(window.address)
            return f"Focused {app.name}"
        if action.action == "app.focus":
            raise ValueError(f"No matching {app.name} window")
        if target != desktop.active_workspace:
            await self.hypr.workspace(target)
        await self.hypr.launch_exec(app.launch_command(new_window=bool(matches) or want_new_window), target)
        await self.focus_launched(app.wm_class, target)
        return f"Opening {app.name} on workspace {target}"

    async def _key(self, combo: str):
        if self.vinput is not None:
            await self.vinput.key_combo(combo)
        else:
            await _run("wtype", *_combo_args(combo))

    async def _scroll(self, dy: int):
        if self.vinput is not None:
            await self.vinput.scroll(dy)
        else:
            for _ in range(abs(dy)):
                await self._key("Down" if dy > 0 else "Up")

    def stop_cruise(self):
        if self._cruise:
            self._cruise.cancel()
            self._cruise = None

    async def _scroll_loop(self):
        try:
            while True:
                # Higher speeds both tick faster AND step slightly larger so "faster" feels unmistakable.
                speed = max(0.5, float(self._speed))
                step = max(1, round(speed / 2.0)) if speed >= 3.0 else 1
                interval = max(0.06, 0.30 / min(speed, 4.0))
                await asyncio.sleep(interval)
                await self._scroll(self._cruise_dir * step)
        except (OSError, RuntimeError, ValueError):
            self._cruise = None

    async def _media(self, name: str, seconds: int = 0):
        command, method = {
            "media.play_pause": (["play-pause"], "PlayPause"),
            "media.next": (["next"], "Next"), "media.prev": (["previous"], "Previous"),
            "media.seek": (["position", f"{abs(seconds)}{'+' if seconds > 0 else '-'}"], "Seek"),
        }[name]
        try:
            await _run("playerctl", *command)
            return
        except (OSError, RuntimeError) as exc:
            original = exc
        try:
            players = await _run("busctl", "--user", "--no-pager", "--no-legend", "list")
            for player in re.findall(r"^org\.mpris\.MediaPlayer2\.[\w.-]+", players, re.MULTILINE):
                extra = ["x", str(seconds * 1_000_000)] if seconds else []
                try:
                    await _run("busctl", "--user", "call", player, "/org/mpris/MediaPlayer2",
                               "org.mpris.MediaPlayer2.Player", method, *extra)
                    return
                except RuntimeError:
                    continue
        except (OSError, RuntimeError):
            pass
        try:
            app = _active(await self.hypr.snapshot()).app_class.casefold()
        except (TypeError, OSError, RuntimeError, ValueError) as exc:
            if isinstance(original, FileNotFoundError):
                raise original from exc
            raise RuntimeError("No active player or desktop available") from exc
        if not re.search(r"(?:^|[.-])(?:zen|firefox|chromium|chrome|brave|mpv|vlc|youtube|vivaldi|opera)(?:$|[.-])", app):
            raise RuntimeError("No active player found via playerctl, MPRIS or browser")
        if seconds:
            for _ in range(max(1, round(abs(seconds) / 5))):
                await self._key("Right" if seconds > 0 else "Left")
        else:
            await self._key({"media.play_pause": "space", "media.next": "SHIFT+N", "media.prev": "SHIFT+P"}[name])

    async def _level(self, name: str, args: dict):
        audio = name == "audio.adjust"
        previous = None
        if self.undo is not None:
            try:
                if audio:
                    previous = round(float((await _run("wpctl", "get-volume", _SINK)).split()[1]) * 100)
                else:
                    current, maximum = await asyncio.gather(_run("brightnessctl", "get"), _run("brightnessctl", "max"))
                    previous = round(100 * int(current) / int(maximum))
            except (OSError, RuntimeError, ValueError, IndexError, ZeroDivisionError):
                pass
        if "percent" in args:
            value = f'{int(args["percent"])}%'
        else:
            delta = int(args["delta"])
            value = f"{abs(delta)}%{'+' if delta >= 0 else '-'}"
        await self._set_level(audio, value, args.get("boost", False) or args.get("percent", args.get("delta", 0)) > 100)
        if previous is not None:
            self.undo.push("volume" if audio else "brightness", {"percent": previous})

    async def _set_level(self, audio: bool, value: str, boost: bool):
        if audio:
            await _run("wpctl", "set-volume", "-l", "1.5" if boost else "1", _SINK, value)
        else:
            await _run("brightnessctl", "set", value)

    async def _place(self, w: WindowInfo, x: int, y: int, width: int, height: int):
        if w.fullscreen:
            await self.hypr.toggle_fullscreen()
        if not w.floating:
            await self.hypr.toggle_floating()
        await self.hypr.resize_active_exact(width, height)
        await self.hypr.move_active_exact(x, y)

    async def _layout(self, name: str, args: dict):
        snap = await self.hypr.snapshot()
        monitor = next((m for m in snap.monitors if m.focused), None)
        if not monitor:
            raise RuntimeError("No focused monitor")
        width, height = round(monitor.logical_width), round(monitor.logical_height)
        if name == "window.pip":
            w = _active(snap)
            pin = w.address not in getattr(self.hypr, "pinned", set())
            pw = min(width // 3, height // 2)
            ph = round(pw * 9 / 16)
            await self._place(w, monitor.x + width - pw - 24, monitor.y + height - ph - 24, pw, ph)
            if pin:
                await self.hypr.pin_active()
            if self.undo is not None:
                self.undo.push("window_pip", {"window": w, "pin": pin, "address": w.address})
            return
        apps = [self.apps.resolve(args[side]) for side in ("left", "right")]
        if not all(apps) or apps[0].wm_class == apps[1].wm_class:
            raise ValueError("Choose two different installed apps")
        for i, app in enumerate(apps):
            window = next((w for w in snap.windows if w.workspace_id == snap.active_workspace
                           and w.app_class.casefold() == app.wm_class.casefold()), None)
            if not window:
                await self.hypr.launch_exec(app.launch_command(new_window=True), snap.active_workspace)
                window = await self.hypr.wait_for_window(app.wm_class, workspace=snap.active_workspace)
            if not window:
                raise RuntimeError(f"Could not open {app.name}")
            await self.hypr.focus_address(window.address)
            await self._place(window, monitor.x + i * (width // 2), monitor.y, width // 2, height)

    async def execute_undo(self) -> ExecutionResult:
        return await self.execute(LocalAction(0, "kite.undo", {}, "undo"))

    async def _undo(self):
        entry = self.undo.pop() if self.undo is not None else None
        if entry is None:
            raise ValueError("Nothing to undo")
        kind, data = entry
        try:
            if data.get("address"):
                await self.hypr.focus_address(data["address"])
            match kind:
                case "workspace":
                    await self.hypr.workspace(data["workspace"])
                case "volume" | "brightness":
                    await self._set_level(kind == "volume", f'{data["percent"]}%', data["percent"] > 100)
                case "tab_closed":
                    await self._key(_KEYS["tab.reopen"])
                case "window_fullscreen":
                    await self.hypr.toggle_fullscreen()
                case "window_float":
                    await self.hypr.toggle_floating()
                case "window_move":
                    await self.hypr.move_to_workspace(data["workspace"], follow=True)
                case "window_pip":
                    w = data["window"]
                    if data["pin"]:
                        await self.hypr.pin_active()
                    if w.floating:
                        await self.hypr.resize_active_exact(w.width, w.height)
                        await self.hypr.move_active_exact(w.x, w.y)
                    else:
                        await self.hypr.toggle_floating()
                    if w.fullscreen:
                        await self.hypr.toggle_fullscreen()
                case _:
                    raise ValueError(f"Unknown undo operation {kind}")
        except BaseException:
            self.undo.push(kind, data)
            raise
        return "Undid " + kind.replace("_", " ")

    async def _recipe(self, steps: list):
        if not safe_recipe(steps):
            raise ValueError("Unsafe shortcut")
        for kind, *args in steps:
            match kind:
                case "k":
                    await self._key(args[0])
                case "s":
                    await self._scroll(args[0])
                case "wait":
                    await asyncio.sleep(args[0] / 1000)
                case "h":
                    await self.hypr.dispatch_action(*args)
                case "sh":
                    await _run(*(shlex.split(args[0]) if isinstance(args[0], str) else args[0]))
                case "url":
                    await self.open_zen(args[0], args[1] if len(args) > 1 else None)
                case "app":
                    await self._app(LocalAction(1, "app.open", {"app": args[0], "workspace": args[1] if len(args) > 1 else None}))

    async def _execute(self, action: LocalAction) -> str:
        name, args = action.action, action.args
        if name in _KEYS:
            address = None
            if name == "tab.close" and self.undo is not None:
                address = (await self.hypr.snapshot()).active_window
            await self._key(_KEYS[name])
            if name == "tab.close" and self.undo is not None:
                self.undo.push("tab_closed", {"address": address})
            return action.raw_transcript or name
        match name:
            case "batch":
                return " · ".join([await self._execute(step) for step in args["steps"]])
            case "skill.replay":
                await self._recipe(args["actions"])
            case "kite.undo":
                return await self._undo()
            case "kite.repeat":
                if self._last is None or monotonic() - self._last_at > 60:
                    raise ValueError("Nothing recent to repeat")
                return await self._execute(self._last)
            case "app.open" | "app.focus":
                return await self._app(action)
            case "workspace.switch" | "workspace.prev":
                if self.undo is not None:
                    previous = (await self.hypr.snapshot()).active_workspace
                if name == "workspace.prev":
                    await self.hypr.dispatch_action("workspace", "previous")
                else:
                    await self.hypr.workspace(args["workspace"])
                if self.undo is not None and previous != args.get("workspace"):
                    self.undo.push("workspace", {"workspace": previous})
            case "window.move" | "window.fullscreen" | "window.float":
                if self.undo is not None:
                    snap = await self.hypr.snapshot()
                if name == "window.move":
                    await self.hypr.move_to_workspace(args["workspace"], follow=args.get("follow", False))
                elif name == "window.fullscreen":
                    await self.hypr.toggle_fullscreen()
                else:
                    await self.hypr.toggle_floating()
                if self.undo is not None:
                    self.undo.push(name.replace(".", "_"), {"workspace": snap.active_workspace, "address": snap.active_window})
            case "window.close":
                await self.hypr.close_active()
            case "window.other":
                snap = await self.hypr.snapshot()
                other = next((w for w in snap.windows if w.workspace_id == snap.active_workspace and w.address != snap.active_window), None)
                if not other:
                    raise ValueError("No other window")
                await self.hypr.focus_address(other.address)
            case "window.close_dir" | "window.focus_dir" | "window.swap_dir":
                target = find_window_by_direction(await self.hypr.snapshot(), args["direction"], args.get("app_query"))
                if not target:
                    raise ValueError("No matching window in that direction")
                if name == "window.focus_dir":
                    await self.hypr.focus_address(target.address)
                elif name == "window.close_dir":
                    await self.hypr.dispatch_action("closewindow", "address:" + target.address)
                else:
                    await self.hypr.dispatch_action("swapwindow", "address:" + target.address)
            case "window.pip" | "window.split":
                await self._layout(name, args)
            case "audio.mute":
                await _run("wpctl", "set-mute", _SINK, args.get("state", "toggle"))
            case "audio.adjust" | "brightness.adjust":
                await self._level(name, args)
            case "media.play_pause" | "media.next" | "media.prev" | "media.seek":
                await self._media(name, args.get("seconds", 0))
            case "tab.select":
                await self._key(f'CTRL+{args["number"]}')
            case "browser.zoom":
                await self._key({"in": "CTRL+equal", "out": "CTRL+minus", "reset": "CTRL+0"}[args["direction"]])
            case "scroll.step":
                if "key" in args:
                    await self._key(args["key"])
                else:
                    await self._scroll(args["dy"])
            case "cruise.scroll":
                sign = 1 if args["direction"] == "down" else -1
                if self._cruise is not None and not self._cruise.done():
                    self._cruise_dir = sign
                else:
                    self.stop_cruise()
                    self._cruise_dir = sign
                    self._speed_idx = 1
                    self._speed = _CRUISE_SPEEDS[self._speed_idx]
                    await self._scroll(sign)
                    self._cruise = asyncio.create_task(self._scroll_loop())
            case "cruise.speed":
                if args.get("direction"):
                    self._cruise_dir = 1 if args["direction"] == "down" else -1
                if self._cruise is None or self._cruise.done():
                    # If user says "keep scrolling down faster", start cruising at faster speed directly!
                    if args.get("direction"):
                        self._speed_idx = 2 if args["delta"] > 0 else 0
                        self._speed = _CRUISE_SPEEDS[self._speed_idx]
                        await self._scroll(self._cruise_dir)
                        self._cruise = asyncio.create_task(self._scroll_loop())
                    else:
                        raise ValueError("Not scrolling")
                else:
                    step = 1 if args["delta"] > 0 else -1
                    self._speed_idx = max(0, min(len(_CRUISE_SPEEDS) - 1, self._speed_idx + step))
                    self._speed = _CRUISE_SPEEDS[self._speed_idx]
            case "cruise.stop" | "kite.stop":
                self.stop_cruise()
            case "keyboard.copy" | "keyboard.paste":
                await self._key("CTRL+C" if name == "keyboard.copy" else "CTRL+V")
            case "keyboard.combo":
                await self._key(args["combo"])
            case "keyboard.clear":
                await self._key("CTRL+A")
                await self._key("BackSpace")
            case "web.open" | "web.search":
                url = args["url"] if name == "web.open" else "https://www.google.com/search?" + urlencode({"q": args["query"]})
                parsed = urlsplit(url)
                if parsed.scheme not in {"http", "https"} or not parsed.hostname:
                    raise ValueError("Expected an HTTP(S) URL")
                if args.get("browser") == "zen" or shutil.which("zen-browser"):
                    return await self.open_zen(
                        url, args.get("workspace"), new_window=bool(args.get("new_window"))
                    )
                await _run("xdg-open", url)
            case _:
                raise ValueError(f"Unknown local action {name}")
        return action.raw_transcript or name
