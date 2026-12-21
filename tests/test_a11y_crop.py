import asyncio
from io import BytesIO
import os

from PIL import Image
import pytest

from skydive.protocol import MonitorInfo
from skydive.vision import a11y, capture


def test_compact():
    field = a11y.UiElement("e1", "entry", "To", "A\nB", [1, 2, 3, 4], True, ["click"])
    secret = a11y.UiElement("e2", "password text", "secret", "hidden", [1]*4, False, [])
    assert a11y.A11yClient.compact_text([field, secret]).splitlines() == [
        'e1 entry "To" value="A\\nB" [1,2,3,4] focused click',
        "e2 password text [1,1,1,1]",
    ]


def test_worker_roundtrip(tmp_path, monkeypatch):
    # Run the real system-Python protocol and traversal against inert controls.
    script = tmp_path / "controls.py"
    script.write_text(f"import sys\nsys.path.insert(0, {str(a11y._WORKER.parent)!r})\n" + """
import atspi_worker as w
from types import SimpleNamespace

class Node:
    def __init__(self, role, *children):
        self.role, self.children = role, children
    def get_child_count(self): return len(self.children)
    def get_child_at_index(self, i): return self.children[i]
    def get_process_id(self): return 1234
    def get_role(self): return self.role
    def get_role_name(self): return self.role.value_nick
    def get_state_set(self): return self
    def contains(self, state): return True
    def get_extents(self, coord): return SimpleNamespace(x=1,y=2,width=30,height=40)
    def get_name(self):
        assert self.role != w.R.PASSWORD_TEXT
        return "Send"
    def is_text(self): raise AssertionError("password text access")
    def is_action(self): return True
    def get_n_actions(self): return 2
    def get_action_name(self, i): return ["menu", "click"][i]
    def do_action(self, i): return i == 1
    def grab_focus(self): return True
    def is_editable_text(self): return self.role == w.R.PASSWORD_TEXT
    def set_text_contents(self, text): return text == "example"

window = Node(w.R.FRAME, Node(w.R.LINK), Node(w.R.PASSWORD_TEXT))
desktop = Node(None, Node(w.R.APPLICATION, window))
w.Atspi.get_desktop = lambda i: desktop
w.check_bus = lambda: None
w.main()
""")
    monkeypatch.setattr(a11y, "_WORKER", script)

    async def check():
        client = a11y.A11yClient()
        await client.start()
        try:
            elements = await client.snapshot(1234)
            assert [e.id for e in elements] == ["e1", "e2"]
            assert elements[0].name == "Send"
            assert elements[1].name == elements[1].value == ""
            for key, action in [("e1", "click"), ("e2", "focus"), ("e2", "fill")]:
                reply = await client.act(key, action, "example")
                assert reply["ok"] and reply["bounds"] == [1, 2, 30, 40]
            assert len(await client.snapshot(max_elements=1)) == 1
            assert not (await client.act("e2", "focus"))["ok"]
            assert await client.snapshot(999) == []
            assert not (await client.act("e1", "click"))["ok"]
        finally:
            await client.stop()
    asyncio.run(check())


def test_timeout(tmp_path, monkeypatch):
    script = tmp_path / "slow.py"
    script.write_text("import time; time.sleep(10)")
    monkeypatch.setattr(a11y, "_WORKER", script)
    monkeypatch.setattr(a11y, "_TIMEOUT", 0.05)

    async def check():
        client = a11y.A11yClient()
        assert await asyncio.wait_for(client.snapshot(), 1) == []
        assert client._proc is None
    asyncio.run(check())


def test_missing_bus(monkeypatch):
    monkeypatch.setenv("AT_SPI_BUS_ADDRESS", "unix:path=/nonexistent/skydive-test-bus")
    async def check():
        client = a11y.A11yClient()
        try:
            assert await client.snapshot() == []
        finally:
            await client.stop()
    asyncio.run(check())


def test_crop_clipping(monkeypatch):
    monitor = MonitorInfo(1, "left", -100, 10, 200, 100, 2)

    async def fake_run(*args):
        assert args == ("grim", "-g", "-100,10 20x10", "-t", "ppm", "-s", "2", "-")
        return b"P6\n40 20\n255\n" + bytes(40 * 20 * 3)

    monkeypatch.setattr(capture, "_run", fake_run)
    capturer = capture.ScreenCapturer()
    frame = asyncio.run(capturer.grab_crop(monitor, -110, 5, 30, 15))
    assert frame.to_logical(20, 10) == (-90, 15)
    assert capturer.last_hash is None
    with pytest.raises(ValueError):
        asyncio.run(capturer.grab_crop(monitor, 100, 10, 1, 1))


@pytest.mark.skipif(not os.getenv("HYPRLAND_INSTANCE_SIGNATURE"), reason="needs Hyprland")
def test_live_crop():
    async def check():
        monitor = next(m for m in await capture._monitors() if m.focused)
        frame = await capture.ScreenCapturer().grab_crop(None, monitor.x, monitor.y, 160, 80)
        with Image.open(BytesIO(frame.jpeg_bytes)) as image:
            image.load()
            assert image.format == "JPEG"
            assert image.size == (round(160 * monitor.scale), round(80 * monitor.scale))
            assert image.size == (frame.width, frame.height)
        assert frame.to_logical(frame.width, frame.height) == (monitor.x + 160, monitor.y + 80)
    asyncio.run(check())
