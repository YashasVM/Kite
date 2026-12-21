import asyncio
import json
import os
import socket
import sqlite3
import struct

import pytest

from skydive.protocol import MonitorInfo
from skydive.vision import input as wi
from skydive.vision.browser import ZenInspector, decompress_mozlz4


def block(size, payload):
    return b"mozLz40\0" + struct.pack("<I", size) + payload


def test_mozlz4():
    expected = b"ab" * 140 + b"12345"
    encoded = block(len(expected), b"\x2fab\x02\x00\xff\x04\x5012345")
    assert decompress_mozlz4(encoded) == expected
    for bad in (b"", encoded[:-1], block(4, b"\x00\0\0"), block(15, b"\xf0")):
        with pytest.raises(ValueError):
            decompress_mozlz4(bad)


def test_tabs(tmp_path, monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path))
    profile = tmp_path / ".zen" / "current"
    recovery = profile / "sessionstore-backups/recovery.jsonlz4"
    recovery.parent.mkdir(parents=True)
    stale = tmp_path / ".zen/old/places.sqlite"
    stale.parent.mkdir()
    stale.touch()
    os.utime(stale, (1, 1))
    entry = {"title": "Example", "url": "https://example.org/"}
    tab = {"entries": [entry, {"url": "forward"}], "index": 1}
    raw = json.dumps({"windows": [{"selected": 2, "tabs": [tab, tab]},
                                  {"selected": 1, "tabs": [tab]}]}).encode()
    n, remainder = divmod(len(raw) - 15, 255)
    recovery.write_bytes(block(len(raw), b"\xf0" + b"\xff" * n + bytes([remainder]) + raw))
    zen = ZenInspector()
    assert zen.profile == profile
    assert zen.open_tabs() == [
        dict(entry, window=1, index=1, active=False),
        dict(entry, window=1, index=2, active=True),
        dict(entry, window=2, index=1, active=True)]
    assert len(zen.open_tabs(1)) == 1
    assert zen.compact_tabs(2).splitlines()[1] == "* 1.2 Example https://example.org/"
    recovery.write_bytes(b"broken")
    assert zen.open_tabs() == []


def test_history(tmp_path):
    zen = ZenInspector(tmp_path)
    assert zen.search_history("") == []
    path = tmp_path / "places.sqlite"
    assert not path.exists()
    db = sqlite3.connect(path)
    try:
        db.execute("CREATE TABLE moz_places(title TEXT, url TEXT, last_visit_date INTEGER)")
        db.executemany("INSERT INTO moz_places VALUES (?,?,?)", [
            ("Alpha", "one", 10), (None, "alpha%_", 30), ("alpha", "bookmark", None),
            ("Other", "two", 40)])
        db.commit()
        db.execute("BEGIN EXCLUSIVE")
        assert [r["url"] for r in zen.search_history("ALPHA")] == ["alpha%_", "one"]
        assert zen.search_history("%_") == zen.search_history("alpha", 1)
        assert zen.search_history("' OR 1=1 --") == []
    finally:
        db.close()


def test_live_zen():
    zen = ZenInspector()
    if zen.profile is None:
        pytest.skip("No Zen profile")
    recovery = zen.profile / "sessionstore-backups/recovery.jsonlz4"
    if recovery.exists():
        assert "windows" in json.loads(decompress_mozlz4(recovery.read_bytes()))
        assert isinstance(zen.open_tabs(), list)
    places = zen.profile / "places.sqlite"
    if places.exists():
        db = sqlite3.connect(places.as_uri() + "?mode=ro&immutable=1", uri=True)
        try:
            expected = db.execute("SELECT count(*) FROM moz_places WHERE last_visit_date IS NOT NULL").fetchone()[0]
            assert len(zen.search_history("")) == min(8, expected)
        finally:
            db.close()


@pytest.fixture
def pointer(monkeypatch):
    async def layout():
        return [MonitorInfo(0, "dummy", 0, 0, 100, 100, 1)]

    sender, receiver = socket.socketpair()
    with sender, receiver:
        async def bind():
            return sender
        monkeypatch.setattr(wi, "_monitors", layout)
        monkeypatch.setattr(wi, "_bind", bind)
        yield wi.WaylandInput(), receiver


def packets(receiver):
    data = receiver.makefile("rb").read()
    result = []
    while data:
        obj, header = struct.unpack_from("=II", data)
        size = header >> 16
        assert obj == 5 and 8 <= size <= len(data)
        result.append((header & 65535, data[8:size]))
        data = data[size:]
    return result


def test_drag(pointer):
    injector, receiver = pointer

    async def check():
        for args in [(-1, 1, 2, 2), (1, 1, 2, 100), (1, 1, 2, 2, "bad"),
                     (1, 1, 2, 2, "left", 0)]:
            with pytest.raises(ValueError):
                await injector.drag(*args)
        await injector.drag(10, 20, 30, 10, "right", 2)
        await injector.release_all()

    asyncio.run(check())
    events = packets(receiver)
    assert [op for op, _ in events] == [1, 4, 2, 4, 1, 4, 1, 4, 2, 4]
    assert [struct.unpack_from("=II", b, 4) for op, b in events if op == 1] == [
        (10*256, 20*256), (20*256, 15*256), (30*256, 10*256)]
    assert [struct.unpack("=II", b[4:]) for op, b in events if op == 2] == [(273, 1), (273, 0)]


def test_cancel_releases_button(pointer, monkeypatch):
    injector, receiver = pointer

    async def cancel(delay):
        raise asyncio.CancelledError

    monkeypatch.setattr(wi.asyncio, "sleep", cancel)
    with pytest.raises(asyncio.CancelledError):
        asyncio.run(injector.drag(0, 0, 10, 20))
    assert injector._sock is None
    assert [struct.unpack("=II", b[4:]) for op, b in packets(receiver) if op == 2] == [(272, 1), (272, 0)]
