"""Read Zen's saved session and checkpointed history without locking its profile."""

import json
from contextlib import closing
from pathlib import Path
import sqlite3

_RECOVERY = "sessionstore-backups/recovery.jsonlz4"


def decompress_mozlz4(data: bytes) -> bytes:
    """Decode a Mozilla size-prefixed raw LZ4 block."""
    if len(data) < 13 or data[:8] != b"mozLz40\0":
        raise ValueError("Invalid MozLZ4 header")
    size = int.from_bytes(data[8:12], "little")
    if size > 128 * 1024 * 1024:
        raise ValueError("Session too large")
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

    def open_tabs(self, max_tabs: int = 20) -> list[dict]:
        """Use Gecko's recovery.jsonlz4 or Zen's zen-sessions.jsonlz4."""
        if self.profile is None or max_tabs <= 0:
            return []
        tabs = []
        seen_urls: set[str] = set()
        # 1. Try Gecko recovery.jsonlz4
        try:
            session = json.loads(decompress_mozlz4((self.profile / _RECOVERY).read_bytes()))
            for w, window in enumerate(session.get("windows", []), 1):
                for i, tab in enumerate(window.get("tabs", []), 1):
                    entries = tab.get("entries", [])
                    index = tab.get("index", len(entries))
                    if not 1 <= index <= len(entries):
                        continue
                    entry = entries[index - 1]
                    url = entry.get("url")
                    if not isinstance(url, str) or not url:
                        continue
                    seen_urls.add(url)
                    tabs.append({"title": entry.get("title") or url, "url": url,
                                 "active": i == window.get("selected", 1),
                                 "window": w, "index": i})
                    if len(tabs) >= max_tabs:
                        return tabs
        except (OSError, ValueError, TypeError, AttributeError, KeyError, IndexError, RecursionError):
            pass
        # 2. Also read Zen's zen-sessions.jsonlz4 (pinned/workspace tabs)
        try:
            zs = json.loads(decompress_mozlz4((self.profile / _ZEN_SESSIONS).read_bytes()))
            for i, tab in enumerate(zs.get("tabs", []), 1):
                entries = tab.get("entries", [])
                index = tab.get("index", len(entries))
                if not 1 <= index <= len(entries):
                    continue
                entry = entries[index - 1]
                url = entry.get("url")
                if not isinstance(url, str) or not url or url in seen_urls:
                    continue
                seen_urls.add(url)
                tabs.append({"title": entry.get("title") or url, "url": url,
                             "active": bool(tab.get("selected", False)),
                             "window": 1, "index": len(tabs) + 1})
                if len(tabs) >= max_tabs:
                    return tabs
        except (OSError, ValueError, TypeError, AttributeError, KeyError, IndexError, RecursionError):
            pass
        return tabs

    def compact_tabs(self, max_tabs: int = 12) -> str:
        lines = []
        for tab in self.open_tabs(max_tabs):
            title = " ".join(str(tab["title"]).split())
            url = " ".join(tab["url"].split())
            label = f"{title[:80]} " if title != url else ""
            mark = "*" if tab["active"] else "-"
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
