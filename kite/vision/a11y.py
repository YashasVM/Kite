"""Serialized access to the system Python AT-SPI worker."""
import asyncio
from dataclasses import dataclass
import json
from pathlib import Path

_WORKER = Path(__file__).with_name("atspi_worker.py")
_TIMEOUT = 0.5


@dataclass(slots=True)
class UiElement:
    id: str
    role: str
    name: str
    value: str
    bounds: list[int]
    focused: bool
    actions: list[str]

    def compact_line(self) -> str:
        parts = [self.id, self.role]
        if "password" not in self.role.lower():
            if self.name:
                parts.append(json.dumps(self.name, ensure_ascii=False))
            if self.value:
                parts.append("value=" + json.dumps(self.value, ensure_ascii=False))
        x, y, w, h = self.bounds
        # Tiny placeholder rectangles are not useful pointer targets.
        if min(w, h) >= 4:
            parts.append(f"@({x + w // 2},{y + h // 2})")
        parts.append("[" + ",".join(map(str, self.bounds)) + "]")
        if self.focused:
            parts.append("focused")
        if self.actions:
            parts.append(",".join(self.actions))
        return " ".join(parts)


class A11yClient:
    def __init__(self):
        self._proc = None
        self._lock = asyncio.Lock()
        self._seq = 0

    async def _start(self):
        if self._proc is None or self._proc.returncode is not None:
            self._proc = await asyncio.create_subprocess_exec(
                "/usr/bin/python3", str(_WORKER), stdin=asyncio.subprocess.PIPE,
                stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.DEVNULL,
                limit=1024 * 1024,
            )

    async def start(self):
        async with self._lock:
            try:
                await self._start()
            except OSError:
                pass

    async def _stop(self):
        proc, self._proc = self._proc, None
        if proc is not None:
            if proc.returncode is None:
                try:
                    proc.kill()
                except ProcessLookupError:
                    pass
            await proc.communicate()

    async def stop(self):
        async with self._lock:
            await self._stop()

    async def _request(self, cmd, **kwargs):
        async with self._lock:
            self._seq += 1
            try:
                async with asyncio.timeout(_TIMEOUT):
                    await self._start()
                    proc = self._proc
                    payload = json.dumps(dict(id=self._seq, cmd=cmd, **kwargs))
                    proc.stdin.write(payload.encode() + b"\n")
                    await proc.stdin.drain()
                    reply = json.loads(await proc.stdout.readline())
                    if isinstance(reply, dict) and reply.get("id") == self._seq:
                        return reply
            except asyncio.CancelledError:
                await self._stop()
                raise
            except (OSError, ValueError, RuntimeError):
                pass
            await self._stop()
            return dict(ok=False, error="Accessibility worker unavailable")

    async def snapshot(self, pid=None, max_elements=35) -> list[UiElement]:
        reply = await self._request("snapshot", pid=pid, max_elements=max_elements)
        try:
            return [UiElement(**item) for item in reply["elements"]] if reply.get("ok") else []
        except (KeyError, TypeError):
            return []

    @staticmethod
    def compact_text(elements) -> str:
        return "\n".join(element.compact_line() for element in elements)

    async def act(self, el_id, action, text="") -> dict:
        return await self._request("act", el_id=el_id, action=action, text=text)
