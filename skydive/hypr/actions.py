"""Execute local intents without passing voice text to a shell."""

import asyncio
import shlex
import shutil
from time import perf_counter
from urllib.parse import urlencode, urlsplit

from skydive.hypr.apps import AppIndex
from skydive.hypr.ipc import HyprClient
from skydive.protocol import ExecutionResult, LocalAction


async def _run(*argv: str):
    proc = await asyncio.create_subprocess_exec(
        *argv, stdout=asyncio.subprocess.DEVNULL, stderr=asyncio.subprocess.PIPE
    )
    try:
        async with asyncio.timeout(5):
            _, stderr = await proc.communicate()
    finally:
        if proc.returncode is None:
            proc.kill()
            await proc.wait()
    if proc.returncode:
        raise RuntimeError(stderr.decode(errors="replace").strip() or f"{argv[0]} exited with {proc.returncode}")


class LocalExecutor:
    def __init__(self, hypr: HyprClient, apps: AppIndex):
        self.hypr = hypr
        self.apps = apps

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
        return ExecutionResult(True, summary, "local", (perf_counter() - start) * 1000, action.raw_transcript)

    async def focus_launched(self, wm_class: str, target: int) -> None:
        try:
            async with asyncio.timeout(2.0):
                while True:
                    snap = await self.hypr.snapshot()
                    for window in snap.windows:
                        if window.workspace_id == target and window.app_class.casefold() == wm_class.casefold():
                            await self.hypr.focus_address(window.address)
                            return
                    await asyncio.sleep(0.08)
        except TimeoutError as exc:
            raise RuntimeError(f"Could not focus {wm_class} on workspace {target} within 2 seconds") from exc

    async def open_zen(self, url: str, workspace: int | None) -> str:
        if not shutil.which("zen-browser"):
            raise FileNotFoundError(2, "zen-browser is not installed", "zen-browser")
        snap = await self.hypr.snapshot()
        target = workspace if workspace is not None else snap.active_workspace
        windows = [w for w in snap.windows if w.app_class.casefold() == "zen"]
        existing = next((w for w in windows if w.workspace_id == target), None)
        if target != snap.active_workspace:
            await self.hypr.workspace(target)
        if existing:
            await self.hypr.focus_address(existing.address)
        # A new tab would otherwise go to Zen on another workspace.
        flag = "--new-window" if windows and not existing else "--new-tab"
        await self.hypr.launch_exec(shlex.join(["zen-browser", flag, url]), workspace=target)
        if not existing:
            await self.focus_launched("zen", target)
        return f"Sent URL to Zen on workspace {target}"

    async def _app(self, action: LocalAction) -> str:
        app = self.apps.resolve(action.args["app"])
        if app is None:
            raise ValueError("Application not installed")
        desktop = await self.hypr.snapshot()
        workspace = action.args.get("workspace")
        current_only = bool(action.args.get("current_workspace"))
        target = workspace if workspace is not None else desktop.active_workspace
        matches = [w for w in desktop.windows if w.app_class.casefold() == app.wm_class.casefold()]
        candidates = [w for w in matches if w.workspace_id == target]
        if workspace is None and not current_only and not candidates:
            candidates = matches
        if candidates:
            window = next((w for w in candidates if w.address == desktop.active_window), candidates[0])
            await self.hypr.focus_address(window.address)
            return f"Focused {app.name}"
        if action.action == "app.focus":
            raise ValueError(f"No matching {app.name} window")
        if target != desktop.active_workspace:
            await self.hypr.workspace(target)
        await self.hypr.launch_exec(app.launch_command(new_window=bool(matches)), target)
        return f"Opening {app.name} on workspace {target}"

    async def _execute(self, action: LocalAction) -> str:
        name, args = action.action, action.args
        sink = "@DEFAULT_AUDIO_SINK@"
        match name:
            case "app.open" | "app.focus":
                return await self._app(action)
            case "workspace.switch":
                await self.hypr.workspace(args["workspace"])
            case "window.move":
                await self.hypr.move_to_workspace(args["workspace"], follow=args.get("follow", False))
            case "window.close":
                await self.hypr.close_active()
            case "window.fullscreen":
                await self.hypr.toggle_fullscreen()
            case "window.float":
                await self.hypr.toggle_floating()
            case "audio.mute":
                await _run("wpctl", "set-mute", sink, args.get("state", "toggle"))
            case "audio.adjust" | "brightness.adjust":
                if "percent" in args:
                    value = f'{int(args["percent"])}%'
                else:
                    delta = int(args["delta"])
                    value = f"{abs(delta)}%{'+' if delta >= 0 else '-'}"
                if name == "audio.adjust":
                    await _run("wpctl", "set-volume", "-l", "1", sink, value)
                else:
                    await _run("brightnessctl", "set", value)
            case "media.play_pause" | "media.next" | "media.prev":
                command = {"media.play_pause": "play-pause", "media.next": "next", "media.prev": "previous"}
                await _run("playerctl", command[name])
            case "keyboard.copy" | "keyboard.paste":
                await _run("wtype", "-M", "ctrl", "-k", "c" if name == "keyboard.copy" else "v", "-m", "ctrl")
            case "web.open" | "web.search":
                url = args["url"] if name == "web.open" else "https://www.google.com/search?" + urlencode({"q": args["query"]})
                parsed = urlsplit(url)
                if parsed.scheme not in {"http", "https"} or not parsed.hostname:
                    raise ValueError("Expected an HTTP(S) URL")
                if args.get("browser") == "zen":
                    return await self.open_zen(url, args.get("workspace"))
                await _run("xdg-open", url)
            case _:
                raise ValueError(f"Unknown local action {name}")
        return action.raw_transcript or name
