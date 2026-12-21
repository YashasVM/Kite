"""Newline-delimited status events and HUD control requests (stop, quit, handsfree)."""

import asyncio
import inspect
import json
from pathlib import Path

from skydive.protocol import HUD_SOCK, HudEvent


class HudServer:
    def __init__(self, on_stop=None, on_quit=None, on_toggle_handsfree=None, path=None):
        self.path = Path(path) if path else HUD_SOCK()
        self.on_stop = on_stop
        self.on_quit = on_quit
        self.on_toggle_handsfree = on_toggle_handsfree
        self._clients = set()
        self._last = HudEvent("idle").to_json_line().encode()
        self._server = None

    async def start(self):
        self.path.unlink(missing_ok=True)
        self._server = await asyncio.start_unix_server(
            self._client, path=self.path, start_serving=False, limit=4096
        )
        self.path.chmod(0o600)
        await self._server.start_serving()

    async def _invoke(self, cb):
        if cb:
            result = cb()
            if inspect.isawaitable(result):
                await result

    async def _client(self, reader, writer):
        self._clients.add(writer)
        try:
            writer.write(self._last)
            while line := await reader.readline():
                try:
                    command = json.loads(line)
                except (ValueError, RecursionError):
                    continue
                cmd = command.get("cmd") if isinstance(command, dict) else None
                if cmd == "stop":
                    await self._invoke(self.on_stop)
                elif cmd == "quit":
                    await self._invoke(self.on_quit)
                elif cmd == "toggle_handsfree":
                    await self._invoke(self.on_toggle_handsfree)
        except (ConnectionError, ValueError):
            pass
        finally:
            self._clients.discard(writer)
            writer.close()

    async def broadcast(self, event: HudEvent):
        self._last = event.to_json_line().encode()
        for writer in self._clients.copy():
            if writer.is_closing() or writer.transport.get_write_buffer_size() > 65536:
                self._clients.discard(writer)
                writer.close()
            else:
                writer.write(self._last)

    async def stop(self):
        if self._server:
            self._server.close()
            for writer in self._clients:
                writer.close()
            self._clients.clear()
            await self._server.wait_closed()
            self._server = None
        self.path.unlink(missing_ok=True)
