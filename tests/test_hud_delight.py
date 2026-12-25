import asyncio
import json
from contextlib import asynccontextmanager
from pathlib import Path

from kite.hud.server import HudServer
from kite.protocol import HudEvent, OverlayCue


@asynccontextmanager
async def client(server):
    reader, writer = await asyncio.open_unix_connection(server.path)
    try:
        assert await reader.readline() == server._last
        yield reader, writer
    finally:
        writer.close()
        await writer.wait_closed()


def test_cue_and_ui_reach_live_clients_without_replacing_snapshot(tmp_path):
    async def run():
        server = HudServer(path=tmp_path / "hud.sock")
        await server.start()
        try:
            state = HudEvent("acting", revision=17, kind="cruise", badge="Scroll ↓ 1×")
            await server.broadcast(state)
            snapshot = state.to_json_line().encode()
            async with client(server) as (first, _), client(server) as (second, _):
                cue = OverlayCue("highlight", x=125.5, y=22, w=317, h=44, label="Inspecting")
                await server.broadcast_cue(cue)
                assert server._last == snapshot
                await server.broadcast_ui("open_input")
                assert server._last == snapshot
                for reader in first, second:
                    packet = json.loads(await reader.readline())
                    assert packet["type"] == "cue"
                    assert packet == json.loads(cue.to_json_line())
                    assert json.loads(await reader.readline()) == {"type": "ui", "cmd": "open_input"}

                # A reconnect should see the cruise state and no stale UI effects.
                async with client(server) as (late, _):
                    idle = HudEvent("idle", revision=18)
                    await server.broadcast(idle)
                    assert await late.readline() == idle.to_json_line().encode()
        finally:
            await server.stop()

    asyncio.run(asyncio.wait_for(run(), 3))


def test_hud_dispatches_text_chips_and_cruise_adjustments(tmp_path):
    async def run():
        received = []
        done = asyncio.Event()

        async def submit(text):
            received.append(("text", text))

        server = HudServer(
            path=tmp_path / "hud.sock",
            on_submit_text=submit,
            on_chip=lambda action: received.append(("chip", action)),
            on_cruise_adjust=lambda delta: received.append(("cruise", delta)),
            on_stop=done.set,
        )
        await server.start()
        try:
            async with client(server) as (_, writer):
                text = 'Find "café" → notes'
                deltas = ["slower", "faster", "flip", "stop"]
                commands = [
                    {"cmd": "submit_text", "text": None},
                    {"cmd": "chip"},
                    {"cmd": "cruise", "delta": 12},
                    {"cmd": "submit_text", "text": text},
                    {"cmd": "chip", "action": "Undo"},
                    *({"cmd": "cruise", "delta": d} for d in deltas),
                    {"cmd": "stop"},
                ]
                for command in commands:
                    writer.write((json.dumps(command) + "\n").encode())
                await writer.drain()
                await done.wait()
                assert received == [
                    ("text", text),
                    ("chip", "Undo"),
                    *(("cruise", d) for d in deltas),
                ]
        finally:
            await server.stop()

    asyncio.run(asyncio.wait_for(run(), 3))


def test_hud_spatial_overlay_and_controls():
    qml = (Path(__file__).parents[1] / "kite/hud/Hud.qml").read_text()
    assert qml.count("PanelWindow {") == 2
    assert 'WlrLayershell.namespace: "kite-overlay"' in qml
    assert "mask: Region {}" in qml
    assert 'next.type === "cue"' in qml
    for kind in ("click", "double_click", "right_click", "drag", "highlight", "crop", "scroll"):
        assert f'case "{kind}"' in qml
    assert 'next.cmd === "open_input"' in qml
    assert "TextInput {" in qml
    assert "root.inputOpen ? WlrKeyboardFocus.OnDemand : WlrKeyboardFocus.None" in qml
    assert 'cmd: "submit_text"' in qml
    assert 'root.visualMode === "cruise"' in qml
    assert 'cmd: "cruise"' in qml
    assert "event.chips" in qml
    assert 'cmd: "chip"' in qml
