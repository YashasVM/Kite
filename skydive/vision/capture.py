"""Native-scale grim capture with in-memory thumbnail encoding."""

import asyncio
from dataclasses import dataclass
from hashlib import blake2b
from io import BytesIO
import json
from time import perf_counter

from PIL import Image

from skydive.protocol import MonitorInfo


async def _run(*args: str, data: bytes | None = None) -> bytes:
    proc = await asyncio.create_subprocess_exec(
        *args, stdin=asyncio.subprocess.PIPE if data is not None else asyncio.subprocess.DEVNULL,
        stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE,
    )
    try:
        out, err = await proc.communicate(data)
    except asyncio.CancelledError:
        if proc.returncode is None:
            proc.kill()
        await proc.wait()
        raise
    if proc.returncode:
        raise RuntimeError(f"{args[0]} failed: {err.decode(errors='replace').strip()}")
    return out


async def _monitors() -> list[MonitorInfo]:
    monitors = []
    for m in json.loads(await _run("hyprctl", "monitors", "-j")):
        if m.get("disabled"):
            continue
        w, h = m["width"], m["height"]
        if m.get("transform", 0) % 2:
            w, h = h, w
        monitors.append(MonitorInfo(m["id"], m["name"], m["x"], m["y"], w, h,
                                    m["scale"], m["focused"], m["activeWorkspace"]["id"]))
    if not monitors:
        raise RuntimeError("No active Hyprland monitors")
    return monitors


@dataclass(slots=True)
class CapturedFrame:
    jpeg_bytes: bytes
    width: int
    height: int
    logical_x: float
    logical_y: float
    logical_w: float
    logical_h: float
    capture_ms: float
    encode_ms: float
    frame_hash: str
    changed: bool

    def to_logical(self, px: float, py: float) -> tuple[float, float]:
        return (self.logical_x + px * self.logical_w / self.width,
                self.logical_y + py * self.logical_h / self.height)


def _encode(ppm: bytes, limit: int | None) -> tuple[bytes, int, int, str]:
    with Image.open(BytesIO(ppm), formats=["PPM"]) as source:
        image = source
        if limit is not None and source.width == limit * 2 and source.height % 2 == 0:
            image = source.reduce(2)  # Optimized integer BOX filter.
        elif limit is not None and source.width > limit:
            height = max(1, round(source.height * limit / source.width))
            image = source.resize((limit, height), Image.Resampling.BOX)
        digest = blake2b(image.tobytes(), digest_size=16).hexdigest()
        buf = BytesIO()
        if limit is None:
            image.save(buf, "JPEG", quality=94, subsampling=0)
        else:
            image.save(buf, "JPEG", quality=68)
        return buf.getvalue(), image.width, image.height, digest


class ScreenCapturer:
    def __init__(self):
        self.last_hash: str | None = None
        self._lock = asyncio.Lock()

    async def grab(self, monitor: MonitorInfo | None = None, max_width: int = 960) -> CapturedFrame:
        if max_width < 1:
            raise ValueError("max_width must be positive")
        async with self._lock:
            start = perf_counter()
            if monitor is None:
                monitors = await _monitors()
                monitor = next((m for m in monitors if m.focused), monitors[0])
            ppm = await _run("grim", "-o", monitor.name, "-t", "ppm", "-s", str(monitor.scale), "-")
            captured = perf_counter()
            jpeg, w, h, digest = await asyncio.to_thread(_encode, ppm, max_width)
            changed = digest != self.last_hash
            self.last_hash = digest
            return CapturedFrame(
                jpeg, w, h, monitor.x, monitor.y, monitor.logical_width, monitor.logical_height,
                (captured - start) * 1000, (perf_counter() - captured) * 1000, digest, changed,
            )

    async def grab_crop(self, monitor: MonitorInfo | None, x: int, y: int,
                        w: int, h: int) -> CapturedFrame:
        """Capture a global logical rectangle at native scale, clipped to one monitor."""
        async with self._lock:
            start = perf_counter()
            if monitor is None:
                monitors = await _monitors()
                monitor = next((m for m in monitors if m.focused), monitors[0])
            right = min(round(x + w), monitor.x + round(monitor.logical_width))
            bottom = min(round(y + h), monitor.y + round(monitor.logical_height))
            x, y = max(round(x), monitor.x), max(round(y), monitor.y)
            w, h = right - x, bottom - y
            if w <= 0 or h <= 0:
                raise ValueError("Crop must overlap the monitor with positive area")
            ppm = await _run("grim", "-g", f"{x},{y} {w}x{h}", "-t", "ppm",
                             "-s", str(monitor.scale), "-")
            captured = perf_counter()
            jpeg, width, height, digest = await asyncio.to_thread(_encode, ppm, None)
            return CapturedFrame(
                jpeg, width, height, x, y, w, h,
                (captured - start) * 1000, (perf_counter() - captured) * 1000, digest, True,
            )
