"""Hyprland input via wlr-virtual-pointer-v1 and wtype."""

import asyncio
import os
from pathlib import Path
import socket
import struct
from time import monotonic

from kite.protocol import MonitorInfo
from .capture import _monitors, _run

_DISPLAY, _REGISTRY, _DISCOVERED, _MANAGER, _POINTER, _READY = range(1, 7)
_INTERFACE = b"zwlr_virtual_pointer_manager_v1\0"
_BUTTONS = {"left": 272, "right": 273, "middle": 274}
_MODS = {"ctrl", "shift", "alt", "logo", "altgr", "capslock"}
_ALIASES = {"control": "ctrl", "super": "logo", "win": "logo", "meta": "logo"}
_KEYS = {k.lower(): k for k in (
    "Return Escape BackSpace Delete Insert Home End Page_Up Page_Down Left Right Up Down Tab space"
).split()}
_KEYS.update({"enter": "Return", "esc": "Escape", "del": "Delete",
              "pageup": "Page_Up", "pagedown": "Page_Down",
              "pgup": "Page_Up", "pgdn": "Page_Down",
              "/": "slash", ".": "period", ",": "comma", "-": "minus", "=": "equal",
              "[": "bracketleft", "]": "bracketright", ";": "semicolon",
              "'": "apostrophe", "`": "grave", "+": "plus"})
_KEYS.update({f"f{i}": f"F{i}" for i in range(1, 36)})


def _combo_args(combo: str) -> list[str]:
    if combo == "+" or combo.endswith("++"):
        combo = combo[:-1] + "plus"
    parts = [s.strip() for s in combo.split("+")]
    key = parts.pop()
    mods = [_ALIASES.get(s.lower(), s.lower()) for s in parts]
    if (not key or any(m not in _MODS for m in mods) or len(set(mods)) != len(mods)
            or key.lower() in _MODS | _ALIASES.keys() or any(c.isspace() for c in key)):
        raise ValueError(f"Invalid key combination: {combo!r}")
    key = _KEYS.get(key.lower(), key.lower() if len(key) == 1 else key)
    args = []
    for mod in mods:
        args.extend(("-M", mod))
    args.extend(("-k", key))
    for mod in reversed(mods):
        args.extend(("-m", mod))
    return args


def _msg(obj: int, opcode: int, *words: int, payload: bytes = b"") -> bytes:
    body = payload + struct.pack(f"={len(words)}I", *(n & 0xffffffff for n in words))
    return struct.pack("=II", obj, (len(body) + 8) << 16 | opcode) + body


async def _exact(sock: socket.socket, size: int) -> bytes:
    buf = bytearray()
    while len(buf) < size:
        chunk = await asyncio.get_running_loop().sock_recv(sock, size - len(buf))
        if not chunk:
            raise ConnectionError("Wayland disconnected")
        buf.extend(chunk)
    return bytes(buf)


async def _sync(sock: socket.socket, callback: int, requests: bytes) -> int | None:
    await asyncio.get_running_loop().sock_sendall(sock, requests + _msg(_DISPLAY, 0, callback))
    manager = None
    while True:
        obj, header = struct.unpack("=II", await _exact(sock, 8))
        size, op = header >> 16, header & 0xffff
        if size < 8 or size % 4:
            raise ConnectionError("Malformed Wayland event")
        body = await _exact(sock, size - 8)
        if obj == _DISPLAY and op == 0:
            raise ConnectionError(body[12:].rstrip(b"\0").decode(errors="replace"))
        if obj == callback and op == 0:
            return manager
        if obj == _REGISTRY and op == 0:
            name, length = struct.unpack_from("=II", body)
            if body[8:8 + length] == _INTERFACE:
                manager = name


async def _bind() -> socket.socket:
    display = Path(os.environ.get("WAYLAND_DISPLAY", "wayland-0"))
    if not display.is_absolute():
        display = Path(os.environ["XDG_RUNTIME_DIR"]) / display
    sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    sock.setblocking(False)
    try:
        async with asyncio.timeout(3):
            await asyncio.get_running_loop().sock_connect(sock, str(display))
            name = await _sync(sock, _DISCOVERED, _msg(_DISPLAY, 1, _REGISTRY))
            if name is None:
                raise RuntimeError("Compositor lacks zwlr_virtual_pointer_manager_v1")
            # wl_registry.bind(name, interface, version=1, new_id), then use default seat.
            payload = struct.pack("=II", name, len(_INTERFACE)) + _INTERFACE
            payload += bytes(-len(payload) % 4)
            bind = _msg(_REGISTRY, 0, 1, _MANAGER, payload=payload)
            await _sync(sock, _READY, bind + _msg(_MANAGER, 0, 0, _POINTER))
        return sock
    except BaseException:
        sock.close()
        raise


_FRAME = _msg(_POINTER, 4)


def _motion(monitors: list[MonitorInfo], x: float, y: float, stamp: int) -> bytes:
    if not any(m.x <= x < m.x + m.logical_width and m.y <= y < m.y + m.logical_height
               for m in monitors):
        raise ValueError("Pointer outside logical monitor bounds")
    left, top = min(m.x for m in monitors), min(m.y for m in monitors)
    width = max(m.x + m.logical_width for m in monitors) - left
    height = max(m.y + m.logical_height for m in monitors) - top
    return _msg(_POINTER, 1, stamp, int((x - left) * 256), int((y - top) * 256),
                round(width * 256), round(height * 256)) + _FRAME


class WaylandInput:
    def __init__(self):
        self._lock = asyncio.Lock()
        self._sock: socket.socket | None = None
        self._layout: list[MonitorInfo] = []
        self._expires = 0.0

    async def connect(self):
        async with self._lock:
            if self._sock is None:
                self._sock = await _bind()

    async def _refresh_layout(self):
        if monotonic() >= self._expires:
            self._layout = await _monitors()
            self._expires = monotonic() + 0.5

    async def _send(self, x, y, events, *, optional_position=False):
        if (x is None) != (y is None) or (x is None and not optional_position):
            raise ValueError("Supply both coordinates")
        async with self._lock:
            if x is not None:
                await self._refresh_layout()
            stamp = int(monotonic() * 1000)
            data = _motion(self._layout, x, y, stamp) if x is not None else b""
            data += events(stamp)
            if self._sock is None:
                self._sock = await _bind()
            try:
                await asyncio.get_running_loop().sock_sendall(self._sock, data)
            except BaseException:
                self._sock.close()
                self._sock = None
                raise

    async def move(self, x: float, y: float):
        await self._send(x, y, lambda t: b"")

    async def click(self, x: float, y: float, button="left", count=1):
        if button not in _BUTTONS or not isinstance(count, int) or count < 1:
            raise ValueError("Invalid button or click count")

        def events(t):
            return b"".join(_msg(_POINTER, 2, t, _BUTTONS[button], state) + _FRAME
                            for state in (1, 0)) * count

        await self._send(x, y, events)

    async def drag(self, x1: float, y1: float, x2: float, y2: float,
                   button: str = "left", steps: int = 12):
        if button not in _BUTTONS or type(steps) is not int or steps < 1:
            raise ValueError("Invalid button or drag steps")

        def event(state):
            return _msg(_POINTER, 2, int(monotonic() * 1000), _BUTTONS[button], state) + _FRAME

        async with self._lock:
            await self._refresh_layout()
            _motion(self._layout, x2, y2, 0)  # Validate destination before pressing.
            start = _motion(self._layout, x1, y1, int(monotonic() * 1000))
            if self._sock is None:
                self._sock = await _bind()
            send = asyncio.get_running_loop().sock_sendall
            try:
                try:
                    await send(self._sock, start + event(1))
                    for i in range(1, steps + 1):
                        await asyncio.sleep(1 / 120)
                        x = x2 if i == steps else x1 + (x2 - x1) * i / steps
                        y = y2 if i == steps else y1 + (y2 - y1) * i / steps
                        await send(self._sock, _motion(self._layout, x, y, int(monotonic() * 1000)))
                finally:
                    await send(self._sock, event(0))
            except BaseException:
                self._sock.close()
                self._sock = None
                raise

    async def scroll(self, dy: int, x=None, y=None):
        """Scroll in wheel steps, positive down."""
        if not isinstance(dy, int) or abs(dy) > 559240:
            raise ValueError("Expected integer wheel steps")
        await self._send(x, y, lambda t: _msg(_POINTER, 5, 0)
                         + _msg(_POINTER, 7, t, 0, dy * 15 * 256, dy) + _FRAME, optional_position=True)

    async def scroll_at(self, x: float, y: float, dy: int):
        """Send absolute motion and wheel events in the same socket write."""
        await self.scroll(dy, x, y)

    async def paste_text(self, text: str, *, terminal: bool = False):
        async with self._lock:
            try:
                await _run("wl-copy", "--type", "text/plain;charset=utf-8", data=text.encode())
            except FileNotFoundError:
                pass
            else:
                combo = "CTRL+SHIFT+V" if terminal else "CTRL+V"
                await _run("wtype", *_combo_args(combo))
                return
        await self.type_text(text)

    async def type_text(self, text: str):
        async with self._lock:
            await _run("wtype", "-", data=text.encode())

    async def key_combo(self, combo: str):
        async with self._lock:
            await _run("wtype", *_combo_args(combo))

    async def release_all(self):
        # Each click includes its release. wtype releases keys on exit.
        async with self._lock:
            if self._sock is not None:
                self._sock.close()
                self._sock = None
            self._expires = 0
