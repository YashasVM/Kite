import asyncio
import json
from contextlib import asynccontextmanager
from pathlib import Path

from kite.hud.server import HudServer
from kite.protocol import BackgroundJobSnapshot, HudEvent, HudJobsEvent


@asynccontextmanager
async def client(server):
    reader, writer = await asyncio.open_unix_connection(server.path)
    try:
        yield reader, writer
    finally:
        writer.close()
        await writer.wait_closed()


def test_jobs_broadcast_preserves_main_state_and_replays_only_nonempty_shelf(tmp_path):
    async def run():
        server = HudServer(path=tmp_path / "hud.sock")
        await server.start()
        try:
            state = HudEvent("listening", revision=17, capture_id=3)
            await server.broadcast(state)
            snapshot = state.to_json_line().encode()
            job = BackgroundJobSnapshot("obs", "Installing OBS", progress=0.64)
            jobs = HudJobsEvent(jobs=(job.to_hud_dict(),))
            async with client(server) as (first, _), client(server) as (second, _):
                for reader in first, second:
                    assert await reader.readline() == snapshot

                # No empty shelf may precede the first live update.
                await server.broadcast_jobs(jobs)
                assert server._last == snapshot
                for reader in first, second:
                    assert json.loads(await reader.readline()) == {
                        "type": "jobs",
                        "jobs": [job.to_hud_dict()],
                    }

                acting = HudEvent("acting", revision=18)
                await server.broadcast(acting)
                async with client(server) as (late, _):
                    assert await late.readline() == acting.to_json_line().encode()
                    assert await late.readline() == jobs.to_json_line().encode()
                    await server.broadcast_jobs(HudJobsEvent())
                    assert json.loads(await late.readline()) == {"type": "jobs", "jobs": []}

            # Clearing is a live event, but a reconnect gets only the main state.
            async with client(server) as (fresh, _):
                assert await fresh.readline() == acting.to_json_line().encode()
                idle = HudEvent("idle", revision=19)
                await server.broadcast(idle)
                assert await fresh.readline() == idle.to_json_line().encode()
        finally:
            await server.stop()

    asyncio.run(asyncio.wait_for(run(), 3))


def test_job_commands_dispatch_exact_arguments(tmp_path):
    async def run():
        received = []
        done = asyncio.Event()

        async def action(job_id, name):
            received.append(("action", job_id, name))

        server = HudServer(
            path=tmp_path / "hud.sock",
            on_cancel_job=lambda job_id: received.append(("cancel", job_id)),
            on_job_action=action,
            on_stop=done.set,
        )
        await server.start()
        try:
            async with client(server) as (_, writer):
                for command in [
                    {"cmd": "cancel_job", "job_id": 42},
                    {"cmd": "job_action", "action": "open"},
                    {"cmd": "job_action", "job_id": "docs", "action": None},
                    {"cmd": "cancel_job", "job_id": "obs"},
                    {"cmd": "job_action", "job_id": "docs", "action": "show_output"},
                    {"cmd": "stop"},
                ]:
                    writer.write((json.dumps(command) + "\n").encode())
                await writer.drain()
                await done.wait()
                assert received == [("cancel", "obs"), ("action", "docs", "show_output")]
        finally:
            await server.stop()

    asyncio.run(asyncio.wait_for(run(), 3))


def test_job_shelf_is_independent_of_island_and_overlay():
    qml = (Path(__file__).parents[1] / "kite/hud/Hud.qml").read_text()
    handler = qml.split('if (next.type === "jobs") {', 1)[1].split("}", 1)[0]
    assert " ".join(handler.split()) == "root.activeJobs = Array.isArray(next.jobs) ? next.jobs : [] return"
    assert qml.index('next.type === "jobs"') < qml.index("if (!next.state) return")
    assert "root.activeJobs = []" in qml.split("if (!connected) {", 1)[1].split("} else", 1)[0]
    assert qml.count("PanelWindow {") == 2
    island, overlay = qml.split("PanelWindow {")[1:]
    assert "mask: Region { item: islandCluster }" in island
    assert island.index("id: islandCluster") < island.index("id: shell") < island.index("id: jobShelf")
    assert "JobPill {" in island and "modelData: root.activeJobs[" in island
    assert 'root.send({cmd: "cancel_job", job_id: modelData.id})' in island
    for mode in ("idle", "input", "cruise", "listening", "thinking", "running", "brief", "answer", "confirm"):
        assert f'active: root.visualMode === "{mode}"' in island
    assert 'WlrLayershell.namespace: "kite-overlay"' in overlay
    assert "mask: Region {}" in overlay
