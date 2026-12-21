"""Newline-delimited status snapshots, audio frames, and HUD control requests."""

import asyncio
import inspect
import json
from pathlib import Path

from skydive.protocol import HUD_SOCK, HudAudioEvent, HudEvent


class HudServer:
    def __init__(
        self,
        on_stop=None,
        on_quit=None,
        on_toggle_handsfree=None,
        on_toggle_ptt=None,
        on_confirm=None,
        on_reject=None,
        path=None,
    ):
        self.path = Path(path) if path else HUD_SOCK()
        self.on_stop = on_stop
        self.on_quit = on_quit
        self.on_toggle_handsfree = on_toggle_handsfree
        self.on_toggle_ptt = on_toggle_ptt
        self.on_confirm = on_confirm
        self.on_reject = on_reject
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

    async def _invoke(self, cb, *args):
        if cb:
            sig = inspect.signature(cb)
            params = [
                p for p in sig.parameters.values()
                if p.kind in (p.POSITIONAL_ONLY, p.POSITIONAL_OR_KEYWORD)
            ]
            has_varargs = any(p.kind == p.VAR_POSITIONAL for p in sig.parameters.values())
            result = cb(*args) if (has_varargs or len(params) >= len(args)) else cb()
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
                if not isinstance(command, dict):
                    continue
                cmd = command.get("cmd")
                if cmd == "stop":
                    await self._invoke(self.on_stop)
                elif cmd == "quit":
                    await self._invoke(self.on_quit)
                elif cmd == "toggle_handsfree":
                    await self._invoke(self.on_toggle_handsfree)
                elif cmd == "toggle_ptt":
                    await self._invoke(self.on_toggle_ptt)
                elif cmd == "confirm":
                    await self._invoke(self.on_confirm, str(command.get("confirm_id", "")))
                elif cmd == "reject":
                    await self._invoke(self.on_reject, str(command.get("confirm_id", "")))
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

    async def broadcast_audio(self, event: HudAudioEvent):
        """Stream live audio frames without altering the cached state snapshot."""
        if not self._clients:
            return
        payload = event.to_json_line().encode()
        for writer in self._clients.copy():
            if writer.is_closing():
                self._clients.discard(writer)
                writer.close()
            elif writer.transport.get_write_buffer_size() < 8192:
                writer.write(payload)

    async def stop(self):
        if self._server:
            self._server.close()
            for writer in self._clients:
                writer.close()
            self._clients.clear()
            await self._server.wait_closed()
            self._server = None
        self.path.unlink(missing_ok=True)
