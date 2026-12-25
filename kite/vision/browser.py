"""Read Zen's saved session and checkpointed history without locking its profile."""

import json
from contextlib import closing
from pathlib import Path
import sqlite3

try:
    import lz4.block as _lz4
except ImportError:
    _lz4 = None

_RECOVERY = "sessionstore-backups/recovery.jsonlz4"


def _session_size(data: bytes) -> int:
    if len(data) < 13 or data[:8] != b"mozLz40\0":
        raise ValueError("Invalid MozLZ4 header")
    size = int.from_bytes(data[8:12], "little")
    if size > 128 * 1024 * 1024:
        raise ValueError("Session too large")
    return size


def _decode_session(data: bytes) -> bytes:
    if _lz4 is not None:
        size = _session_size(data)
        try:
            result = _lz4.decompress(data[8:])
            if len(result) == size:
                return result
        except (_lz4.LZ4BlockError, ValueError):
            pass
    return decompress_mozlz4(data)


def decompress_mozlz4(data: bytes) -> bytes:
    """Decode a Mozilla size-prefixed raw LZ4 block."""
    size = _session_size(data)
    pos = 12
    out = bytearray()

    def length(n: int) -> int:
        nonlocal pos
        if n == 15:
            while True:
                if pos >= len(data):
                    raise ValueError("Truncated length")
                extra = data[pos]
                pos += 1
                n += extra
                if extra < 255:
                    break
        return n

    while pos < len(data):
        token = data[pos]
        pos += 1
        count = length(token >> 4)
        if pos + count > len(data) or len(out) + count > size:
            raise ValueError("Invalid literal length")
        out.extend(data[pos:pos + count])
        pos += count
        if pos == len(data):
            break
        offset = int.from_bytes(data[pos:pos + 2], "little")
        pos += 2
        if pos > len(data) or not 0 < offset <= len(out):
            raise ValueError("Invalid match offset")
        count = length(token & 15) + 4
        if len(out) + count > size:
            raise ValueError("Invalid match length")
        # Overlapping matches repeat the offset-sized prefix.
        start = len(out) - offset
        prefix = out[start:start + count]
        out.extend((prefix * ((count + offset - 1) // offset))[:count])
    if len(out) != size or pos != len(data):
        raise ValueError("Invalid MozLZ4 size")
    return bytes(out)


_ZEN_SESSIONS = "zen-sessions.jsonlz4"


def _discover() -> Path | None:
    newest = -1
    profile = None
    zen_root = Path.home() / ".zen"
    candidates = list(zen_root.glob("*")) + list((zen_root / "Profiles").glob("*"))
    for path in candidates:
        if not path.is_dir() or path.name == "Profiles":
            continue
        for name in (_RECOVERY, _ZEN_SESSIONS, "places.sqlite"):
            try:
                modified = (path / name).stat().st_mtime_ns
            except OSError:
                continue
            if modified > newest:
                newest, profile = modified, path
    return profile


class ZenInspector:
    def __init__(self, profile: Path | str | None = None):
        self.profile = Path(profile) if profile is not None else _discover()
        self._cache: dict[str, tuple[int, int, list[dict], int]] = {}

    def _tabs(self, name: str) -> tuple[list[dict], int]:
        """Cache only tab summaries, leaving page histories and form data out."""
        if self.profile is None:
            return [], 1
        path = self.profile / name
        try:
            stat = path.stat()
            key = (stat.st_mtime_ns, stat.st_size)
            cached = self._cache.get(name)
            if cached and cached[:2] == key:
                return cached[2], cached[3]
            session = json.loads(_decode_session(path.read_bytes()))
            selected = session.get("selectedWindow", 1)
            windows = session.get("windows", []) if name == _RECOVERY else [session]
            tabs = []
            for w, window in enumerate(windows, 1):
                for i, tab in enumerate(window.get("tabs", []), 1):
                    entries = tab.get("entries", [])
                    index = tab.get("index", len(entries))
                    if type(index) is not int or not 1 <= index <= len(entries):
                        continue
                    entry = entries[index - 1]
                    url = entry.get("url")
                    if not isinstance(url, str) or not url:
                        continue
                    active = (i == window.get("selected", 1) if name == _RECOVERY
                              else bool(tab.get("selected")))
                    tabs.append(dict(title=entry.get("title") or url, url=url,
                                     active=active, window=w, index=i))
        except OSError:
            self._cache.pop(name, None)
            return [], 1
        except (ValueError, TypeError, AttributeError, KeyError, IndexError, RecursionError):
            tabs, selected = [], 1
        self._cache[name] = (*key, tabs, selected)
        return tabs, selected

    def open_tabs(self, max_tabs: int = 20) -> list[dict]:
        if max_tabs <= 0:
            return []
        recovery, _ = self._tabs(_RECOVERY)
        tabs = [tab.copy() for tab in recovery[:max_tabs]]
        if len(tabs) < max_tabs:
            seen = {tab["url"] for tab in tabs}
            pinned, _ = self._tabs(_ZEN_SESSIONS)
            for tab in pinned:
                if tab["url"] not in seen:
                    seen.add(tab["url"])
                    tabs.append(dict(tab, index=len(tabs) + 1))
                    if len(tabs) >= max_tabs:
                        break
        return tabs

    def active_tab(self) -> dict | None:
        """Prefer Gecko's selected window, including tabs beyond the display limit."""
        tabs, selected = self._tabs(_RECOVERY)
        active = [t for t in tabs if t["active"]]
        if active:
            return next((t for t in active if t["window"] == selected), active[0]).copy()
        return next((t.copy() for t in self._tabs(_ZEN_SESSIONS)[0] if t["active"]), None)

    def compact_tabs(self, max_tabs: int = 12) -> str:
        if max_tabs <= 0:
            return ""
        tabs = self.open_tabs(max_tabs)
        active = self.active_tab()
        if active and active not in tabs:
            tabs[max_tabs - 1:] = [active]
        lines = []
        for tab in tabs:
            title = " ".join(str(tab["title"]).split())
            url = " ".join(tab["url"].split())
            label = f"{title[:80]} " if title != url else ""
            mark = "*" if tab == active else "-"
            lines.append(f"{mark} {tab['window']}.{tab['index']} {label}{url[:160]}")
        return "\n".join(lines)

    def search_history(self, query: str, limit: int = 8) -> list[dict]:
        """Immutable reads skip uncheckpointed WAL records and never lock Zen."""
        if self.profile is None or limit <= 0:
            return []
        uri = (self.profile / "places.sqlite").absolute().as_uri() + "?mode=ro&immutable=1"
        pattern = "%" + query.replace("!", "!!").replace("%", "!%").replace("_", "!_") + "%"
        try:
            with closing(sqlite3.connect(uri, uri=True)) as db:
                db.row_factory = sqlite3.Row
                rows = db.execute("""
                    SELECT coalesce(title, '') AS title, url, last_visit_date
                    FROM moz_places
                    WHERE last_visit_date IS NOT NULL
                      AND (title LIKE ? ESCAPE '!' OR url LIKE ? ESCAPE '!')
                    ORDER BY last_visit_date DESC LIMIT ?
                """, (pattern, pattern, limit))
                return [dict(row) for row in rows]
        except sqlite3.Error:
            return []
