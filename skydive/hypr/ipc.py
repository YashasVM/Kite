"""Hyprland 0.57 Lua IPC and event-driven desktop snapshots."""

import asyncio
from contextlib import suppress
import json
import os
from pathlib import Path
import re
from time import monotonic

from skydive.protocol import DesktopSnapshot, MonitorInfo, WindowInfo


class HyprClient:
    def __init__(self):
        self.directory = Path(os.environ.get("XDG_RUNTIME_DIR", f"/run/user/{os.getuid()}")) / "hypr" / os.environ.get("HYPRLAND_INSTANCE_SIGNATURE", "")
        self._cache: DesktopSnapshot | None = None
        self._expires = 0.0
        self._listener: asyncio.Task | None = None
        self._lock = asyncio.Lock()

    async def request(self, cmd: str) -> str:
        async with asyncio.timeout(2):
            reader, writer = await asyncio.open_unix_connection(self.directory / ".socket.sock")
            try:
                writer.write(cmd.encode())
                await writer.drain()
                return (await reader.read()).decode(errors="replace")
            finally:
                writer.close()
                await writer.wait_closed()

    async def dispatch(self, cmd: str) -> str:
        reply = (await self.request("/dispatch " + cmd)).strip()
        if reply != "ok":
            raise RuntimeError(reply or "Empty Hyprland reply")
        self._expires = 0
        return reply

    async def start(self):
        if self._listener is None:
            self._listener = asyncio.create_task(self._events())
        try:
            await self.refresh()
        except BaseException:
            await self.stop()
            raise

    async def stop(self):
        if self._listener:
            self._listener.cancel()
            with suppress(asyncio.CancelledError):
                await self._listener
            self._listener = None
        self._expires = 0

    async def _events(self):
        while True:
            try:
                reader, writer = await asyncio.open_unix_connection(self.directory / ".socket2.sock")
                try:
                    await self.refresh()
                    while await reader.read(65536):
                        # Events omit geometry. Coalesce bursts before reading authoritative state.
                        self._expires = 0
                        await asyncio.sleep(0.015)
                        await self.refresh()
                finally:
                    writer.close()
                    await writer.wait_closed()
            except (OSError, ValueError, KeyError):
                pass
            self._expires = 0
            await asyncio.sleep(0.5)

    async def snapshot(self) -> DesktopSnapshot:
        if self._cache is None or monotonic() >= self._expires:
            return await self.refresh()
        return self._cache

    async def refresh(self, *, force: bool = False) -> DesktopSnapshot:
        async with self._lock:
            if not force and self._cache is not None and monotonic() < self._expires:
                return self._cache
            outputs, clients, active = map(json.loads, await asyncio.gather(
                self.request("j/monitors"), self.request("j/clients"), self.request("j/activewindow")
            ))
            for m in outputs:
                if int(m.get("transform", 0)) % 2:
                    m["width"], m["height"] = m["height"], m["width"]
            monitors = tuple(MonitorInfo(
                m["id"], m["name"], m["x"], m["y"], m["width"], m["height"],
                m["scale"], m["focused"], m["activeWorkspace"]["id"],
            ) for m in outputs)
            windows = tuple(WindowInfo(
                w["address"], w["class"] or w.get("initialClass", ""), w["title"],
                w["workspace"]["id"], *w["at"], *w["size"], w["floating"],
                bool(w["fullscreen"]), w["pid"],
            ) for w in clients if w.get("mapped", True))
            ws = next((m.active_workspace for m in monitors if m.focused), 1)
            self._cache = DesktopSnapshot(ws, active.get("address"), monitors, windows)
            self._expires = monotonic() + 1
            return self._cache

    async def workspace(self, n: int):
        return await self.dispatch(f"hl.dsp.focus({{workspace={int(n)}}})")

    async def focus_address(self, addr: str):
        if not re.fullmatch(r"0x[0-9a-fA-F]+", addr):
            raise ValueError("Invalid window address")
        return await self.dispatch(f'hl.dsp.focus({{window="address:{addr}"}})')

    async def move_to_workspace(self, n: int, follow: bool = False):
        flag = "true" if follow else "false"
        return await self.dispatch(f"hl.dsp.window.move({{workspace={int(n)}, follow={flag}}})")

    async def close_active(self):
        return await self.dispatch("hl.dsp.window.close()")

    async def toggle_fullscreen(self):
        return await self.dispatch('hl.dsp.window.fullscreen({mode="fullscreen"})')

    async def toggle_floating(self):
        return await self.dispatch('hl.dsp.window.float({action="toggle"})')

    async def launch_exec(self, cmd_str: str, workspace: int | None = None):
        if any(ord(c) < 32 for c in cmd_str):
            raise ValueError("Control character in launch command")
        rules = "" if workspace is None else f', {{workspace="{int(workspace)} silent"}}'
        return await self.dispatch(f"hl.dsp.exec_cmd({json.dumps(cmd_str, ensure_ascii=False)}{rules})")

    async def dispatch_action(self, dispatcher: str, args: str = "") -> str:
        """Translate standard Hyprland dispatcher names into Hyprland 0.57.2 Lua."""
        d = dispatcher.strip().lower()
        a = args.strip()
        if d.startswith("hl.dsp."):
            return await self.dispatch(f"{dispatcher} {a}".strip())
        if d == "workspace":
            if a.lstrip("+-").isdigit():
                return await self.workspace(int(a))
            return await self.dispatch(f"hl.dsp.focus({{workspace={json.dumps(a)}}})")
        if d in ("movetoworkspace", "movetoworkspacesilent"):
            follow = d == "movetoworkspace"
            ws, _, selector = a.partition(",")
            ws = ws.strip()
            target = int(ws) if ws.lstrip("+-").isdigit() else json.dumps(ws)
            window = f", window={json.dumps(selector.strip())}" if selector.strip() else ""
            flag = "true" if follow else "false"
            return await self.dispatch(f"hl.dsp.window.move({{workspace={target}{window}, follow={flag}}})")
        if d == "focuswindow":
            if a.startswith("address:"):
                return await self.focus_address(a[len("address:"):])
            return await self.dispatch(f"hl.dsp.focus({{window={json.dumps(a)}}})")
        if d == "killactive":
            return await self.close_active()
        if d == "closewindow":
            if a:
                return await self.dispatch(f"hl.dsp.window.close({{window={json.dumps(a)}}})")
            return await self.close_active()
        if d == "fullscreen":
            return await self.toggle_fullscreen()
        if d == "togglefloating":
            return await self.toggle_floating()
        if d == "exec":
            return await self.launch_exec(a)
        if d == "movefocus":
            dir_map = {"l": "left", "r": "right", "u": "up", "d": "down"}
            direction = dir_map.get(a.lower(), a.lower() or "right")
            return await self.dispatch(f"hl.dsp.focus({{direction={json.dumps(direction)}}})")
        if d == "swapwindow":
            dir_map = {"l": "left", "r": "right", "u": "up", "d": "down"}
            direction = dir_map.get(a.lower(), a.lower() or "right")
            return await self.dispatch(f"hl.dsp.window.swap({{direction={json.dumps(direction)}}})")
        if d == "togglesplit":
            return await self.dispatch('hl.dsp.layout("togglesplit")')
        return await self.dispatch(f"{dispatcher} {a}".strip())
