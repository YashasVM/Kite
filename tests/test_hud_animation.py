"""Exercise the actual Quickshell scene against an isolated HUD socket."""

import json
import os
from pathlib import Path
import shutil
import socket
import subprocess
import time

import pytest


@pytest.mark.skipif(
    not os.environ.get("WAYLAND_DISPLAY") or not shutil.which("quickshell"),
    reason="requires Quickshell on Wayland",
)
def test_voice_crossfade(tmp_path):
    source = Path(__file__).parents[1] / "skydive/hud/Hud.qml"
    scene = tmp_path / "Hud.qml"
    # Sample the rendered layer properties without connecting to the user's daemon.
    monitor = """
        Timer {
            interval: 16
            running: true
            repeat: true
            onTriggered: console.log("HUD_SAMPLE", logoLayer.opacity, waveLayer.opacity,
                                     mark.power, shell.width, root.audioLevel)
        }
    """
    endpoint = str(tmp_path / "hud.sock")
    qml = source.read_text().replace(
        'Quickshell.env("XDG_RUNTIME_DIR") + "/skydive/hud.sock"', json.dumps(endpoint)
    )
    scene.write_text(qml.replace("id: shell", "id: shell" + monitor))

    with socket.socket(socket.AF_UNIX) as server, (tmp_path / "log").open("w+") as log:
        server.bind(endpoint)
        server.listen()
        server.settimeout(5)
        proc = subprocess.Popen(["quickshell", "-p", str(scene)], stdout=log, stderr=log)
        try:
            client, _ = server.accept()
            with client:
                def send(**event):
                    client.sendall((json.dumps(event) + "\n").encode())

                send(state="idle", handsfree=True)
                time.sleep(0.55)
                for capture in (1, 2):
                    send(state="listening", capture_id=capture, handsfree=True)
                    send(type="audio", capture_id=capture, level=0.75, bands=[0.6] * 9)
                    time.sleep(0.08 if capture == 1 else 0.5)
                    send(state="idle", handsfree=True)
                    time.sleep(0.06 if capture == 1 else 0.5)
        finally:
            proc.terminate()
            proc.wait(timeout=5)
        log.seek(0)
        samples = [list(map(float, line.split("HUD_SAMPLE ")[1].split()))
                   for line in log if "HUD_SAMPLE " in line]
    assert any(0 < power < 1 for _, _, power, _, _ in samples)
    assert any(logo > 0 and wave > 0 for logo, wave, *_ in samples)
    assert all(logo + wave > 0.9 for logo, wave, *_ in samples)
    assert any(wave == 1 and width == 114 and level == 0.75
               for _, wave, _, width, level in samples)
    assert samples[-1] == [1, 0, 1, 54, 0]
