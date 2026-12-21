import asyncio
from io import BytesIO
import os
import socket
import struct

from PIL import Image
import pytest

from skydive.protocol import MonitorInfo
from skydive.vision import capture, input as wi

live = pytest.mark.skipif(not os.getenv("HYPRLAND_INSTANCE_SIGNATURE"), reason="needs Hyprland")


@live
def test_live_capture():
    frame = asyncio.run(capture.ScreenCapturer().grab())
    with Image.open(BytesIO(frame.jpeg_bytes)) as image:
        image.load()
        assert image.format == "JPEG"
        assert image.size == (frame.width, frame.height)
    assert frame.changed and frame.frame_hash
    print(f"capture {frame.capture_ms:.2f} ms + encode {frame.encode_ms:.2f} ms"
          f" = {frame.capture_ms + frame.encode_ms:.2f} ms")
    assert (frame.width, frame.height) == (960, 540)
    assert frame.to_logical(100, 200) == (frame.logical_x + 160, frame.logical_y + 320)


@live
def test_live_bind_only():
    async def check():
        injector = wi.WaylandInput()
        try:
            await injector.connect()
            assert injector._sock is not None
        finally:
            await injector.release_all()
    asyncio.run(check())


def test_frame_changes(monkeypatch):
    monitor = MonitorInfo(1, "dummy", -10, 5, 4, 4, 2)
    pixels = iter([0, 0, 255])

    async def fake_run(*args):
        assert args == ("grim", "-o", "dummy", "-t", "ppm", "-s", "2", "-")
        return b"P6\n4 4\n255\n" + bytes([next(pixels)]) * 48

    async def check():
        capturer = capture.ScreenCapturer()
        frames = [await capturer.grab(monitor, 2) for _ in range(3)]
        assert [f.changed for f in frames] == [True, False, True]
        assert frames[0].to_logical(1, 1) == (-9, 6)

    monkeypatch.setattr(capture, "_run", fake_run)
    asyncio.run(check())


def test_pointer_packets_and_bounds(monkeypatch):
    async def layout():
        return [MonitorInfo(0, "left", -100, 0, 100, 100, 1),
                MonitorInfo(1, "right", 10, 0, 1920, 1080, 1.25)]

    async def check():
        sender, receiver = socket.socketpair()
        with sender, receiver:
            async def bind():
                return sender
            monkeypatch.setattr(wi, "_bind", bind)
            injector = wi.WaylandInput()
            for x, y in [(-101, 0), (0, 0), (1546, 0), (10, 864), (10, -1)]:
                with pytest.raises(ValueError):
                    await injector.move(x, y)
            await injector.click(-50, 20, "right", 2)
            await injector.scroll(-2)
            await injector.release_all()
            data = receiver.recv(4096)
            messages = []
            while data:
                obj, header = struct.unpack_from("=II", data)
                assert obj == 5
                size = header >> 16
                assert 8 <= size <= len(data)
                messages.append((header & 65535, data[8:size]))
                data = data[size:]
            assert [op for op, _ in messages] == [1, 4] + [2, 4] * 4 + [5, 7, 4]
            assert struct.unpack("=4I", messages[0][1][4:]) == (50*256, 20*256, 1646*256, 864*256)
            assert [struct.unpack("=II", b[4:]) for op, b in messages if op == 2] == [(273, 1), (273, 0)] * 2
            assert struct.unpack("=ii", messages[-2][1][-8:]) == (-7680, -2)

    monkeypatch.setattr(wi, "_monitors", layout)
    asyncio.run(check())


def test_combos():
    assert wi._combo_args("Ctrl + Shift + T") == [
        "-M", "ctrl", "-M", "shift", "-k", "t", "-m", "shift", "-m", "ctrl"]
    assert wi._combo_args("Super+Enter") == ["-M", "logo", "-k", "Return", "-m", "logo"]
    assert wi._combo_args("esc") == ["-k", "Escape"]
    for bad in ("", "Ctrl+", "Ctrl", "bad+x", "alt++a", "ctrl+control+a"):
        with pytest.raises(ValueError):
            wi._combo_args(bad)
