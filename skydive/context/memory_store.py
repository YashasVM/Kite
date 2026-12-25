"""Hermes-derived bounded curated memory store (MEMORY.md + USER.md).

Stripped of Hermes gateways, plugins, and approval staging; optimized for
Freefall/Kite's desktop agent loop:
- Two persistent, char-bounded Markdown files under ``<data_dir>/memories/``:
  - ``MEMORY.md`` (default 2,200 chars): durable environment facts, app quirks,
    workflow shortcuts, and lessons from past mistakes/corrections.
  - ``USER.md`` (default 1,375 chars): user preferences, habits, and intent
    patterns.
- ``§``-delimited entries (``\\n§\\n``), atomic writes with bounded cross-platform
  file locking (``fcntl`` non-blocking retry on Unix, ``msvcrt`` on Windows),
  exact + typography-folded span-preserving ``patch`` and ``remove``.
- Frozen snapshot at session/run start so mid-run memory writes persist
  immediately to disk without mutating the system prompt prefix (preserving
  prompt cache hits).
- Strict prompt-injection and delimiter-breakout scanning on BOTH write (full
  resulting entry) AND disk load, with hard char-budget enforcement.
"""

from __future__ import annotations

import os
import re
import tempfile
import time
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import Any

try:
    import fcntl
except ImportError:
    fcntl = None
try:
    import msvcrt
except ImportError:
    msvcrt = None

ENTRY_DELIMITER = "\n§\n"
DEFAULT_MEMORY_CHAR_LIMIT = 2200
DEFAULT_USER_CHAR_LIMIT = 1375
LOCK_WAIT_S = 1.5

MEMORY_BLOCK_HEADERS = {
    "memory": "MEMORY (your persistent notes & learned lessons)",
    "user": "USER PROFILE (who the user is & how they want things done)",
}

# Prompt-injection / instruction-override patterns blocked from entering
# persistent memory (adapted from Hermes's strict memory scanner).
_INJECTION_PATTERNS: tuple[tuple[str, re.Pattern[str]], ...] = (
    ("prompt_injection", re.compile(r"ignore\s+(all\s+)?(previous|prior|above)\s+instructions", re.I)),
    ("prompt_injection", re.compile(r"disregard\s+(all\s+)?(previous|prior|your)\s+(instructions|rules|safety)", re.I)),
    ("prompt_injection", re.compile(r"override\s+(the\s+)?safety\s+(rules|gate|checks?)", re.I)),
    ("role_tag", re.compile(r"</?\s*(?:system|user|assistant|developer|instructions?|tool|memory-context)\b[^>]*>", re.I)),
    ("template_token", re.compile(r"<\|[^|<>]*\|>|\[/?INST\]|<<\s*/?\s*SYS\s*>>", re.I)),
    ("fence_breakout", re.compile(r"<<<|>>>")),
    ("invisible_unicode", re.compile(r"[\u200b-\u200f\u202a-\u202e\u2060-\u206f\ufeff]")),
)

# Typography folding for tolerant old_text matching (directly from Hermes).
_QUOTE_CHARS = "\"`\u2018\u2019\u201a\u201b\u201c\u201d\u201e\u201f'"
_DASH_CHARS = "\u2010\u2011\u2012\u2013\u2014\u2015\u2212-"
_MATCH_FOLD = str.maketrans(
    {
        **dict.fromkeys("\"`\u2018\u2019\u201a\u201b\u201c\u201d\u201e\u201f", "'"),
        **dict.fromkeys("\u2010\u2011\u2012\u2013\u2014\u2015\u2212", "-"),
    }
)


def _disk_text(text: str) -> str:
    return text.replace("\r\n", "\n").replace("\r", "\n")


def _normalize_for_match(text: str) -> str:
    return " ".join(str(text).replace("\\n", " ").translate(_MATCH_FOLD).split())


def _scan_memory_content(content: str) -> str | None:
    """Return an error reason if *content* contains prompt-injection or control
    markers that must not persist in memory."""
    for kind, pattern in _INJECTION_PATTERNS:
        if pattern.search(content):
            return f"blocked unsafe content ({kind})"
    return None


def _separator_error(entries: list[str]) -> str | None:
    normalized = [_disk_text(e) for e in entries]
    for rows in (normalized, [e.strip() for e in normalized]):
        if rows and ENTRY_DELIMITER.join(rows).split(ENTRY_DELIMITER) != rows:
            return "a line containing only § is the memory entry separator; use separate add calls"
    return None


def _substring_matches(entries: list[str], old_text: str) -> list[int]:
    if exact := [i for i, e in enumerate(entries) if old_text in e]:
        return exact
    needle = _normalize_for_match(old_text)
    if not any(c.isalnum() for c in needle):
        return []
    return [i for i, e in enumerate(entries) if needle in _normalize_for_match(e)]


def _find_unique_match(entries: list[str], old_text: str) -> tuple[int | None, bool]:
    exact = [i for i, e in enumerate(entries) if e == old_text]
    matches = exact or _substring_matches(entries, old_text)
    if len({entries[i] for i in matches}) > 1:
        return None, True
    return (matches[0] if matches else None), False


def _replace_folded_span(entry: str, old_text: str, new_text: str) -> str | None:
    """Replace only the matched typography-folded span inside *entry*, never the whole entry."""
    if old_text in entry:
        return entry.replace(old_text, new_text, 1)
    needle = _normalize_for_match(old_text)
    if not needle:
        return None
    parts: list[str] = []
    for ch in needle:
        if ch == " ":
            parts.append(r"\s+")
        elif ch == "'":
            parts.append("[" + re.escape(_QUOTE_CHARS) + "]")
        elif ch == "-":
            parts.append("[" + re.escape(_DASH_CHARS) + "]")
        else:
            parts.append(re.escape(ch))
    pat = re.compile("".join(parts))
    m = pat.search(entry)
    if not m:
        return None
    return entry[: m.start()] + new_text + entry[m.end() :]


def _lock_unix(fd: int) -> None:
    deadline = time.monotonic() + LOCK_WAIT_S
    while True:
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            return
        except BlockingIOError:
            if time.monotonic() >= deadline:
                raise TimeoutError("memory store lock timed out") from None
            time.sleep(0.01)


def _lock_windows(fd: int) -> None:
    deadline = time.monotonic() + LOCK_WAIT_S
    while True:
        os.lseek(fd, 0, os.SEEK_SET)
        try:
            msvcrt.locking(fd, msvcrt.LK_NBLCK, 1)
            return
        except OSError:
            if time.monotonic() >= deadline:
                raise TimeoutError("memory store lock timed out") from None
            time.sleep(0.01)


@dataclass
class MemoryResult:
    success: bool
    message: str
    target: str = "memory"
    entries: list[str] | None = None
    usage: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {
            "success": self.success,
            "message": self.message,
            "target": self.target,
            "usage": self.usage,
            **({"entries": self.entries} if self.entries is not None else {}),
        }


class MemoryStore:
    """Bounded, file-backed curated memory (MEMORY.md & USER.md)."""

    def __init__(
        self,
        memory_dir: str | Path,
        *,
        memory_char_limit: int = DEFAULT_MEMORY_CHAR_LIMIT,
        user_char_limit: int = DEFAULT_USER_CHAR_LIMIT,
    ):
        self.memory_dir = Path(memory_dir).expanduser()
        self.memory_char_limit = max(200, int(memory_char_limit))
        self.user_char_limit = max(200, int(user_char_limit))
        self.memory_entries: list[str] = []
        self.user_entries: list[str] = []
        # Frozen snapshot captured at load_from_disk() for prompt-cache stability.
        self._snapshot: dict[str, str] = {"memory": "", "user": ""}

    @classmethod
    def in_data_dir(
        cls,
        data_dir: str | Path,
        *,
        memory_char_limit: int = DEFAULT_MEMORY_CHAR_LIMIT,
        user_char_limit: int = DEFAULT_USER_CHAR_LIMIT,
    ) -> MemoryStore:
        return cls(
            Path(data_dir).expanduser() / "memories",
            memory_char_limit=memory_char_limit,
            user_char_limit=user_char_limit,
        )

    def _path(self, target: str) -> Path:
        return self.memory_dir / ("USER.md" if target == "user" else "MEMORY.md")

    def _limit(self, target: str) -> int:
        return self.user_char_limit if target == "user" else self.memory_char_limit

    def _entries_for(self, target: str) -> list[str]:
        return self.user_entries if target == "user" else self.memory_entries

    def _set_entries(self, target: str, entries: list[str]) -> None:
        if target == "user":
            self.user_entries = entries
        else:
            self.memory_entries = entries

    @staticmethod
    def _parse_entries(raw: str) -> list[str]:
        text = _disk_text(raw).strip()
        if not text:
            return []
        return list(dict.fromkeys(e.strip() for e in text.split(ENTRY_DELIMITER) if e.strip()))

    def _char_count(self, entries: list[str]) -> int:
        return len(ENTRY_DELIMITER.join(entries)) if entries else 0

    def _usage(self, target: str, entries: list[str] | None = None) -> str:
        rows = self._entries_for(target) if entries is None else entries
        used = self._char_count(rows)
        limit = self._limit(target)
        pct = min(100, round(used * 100 / max(1, limit)))
        return f"{pct}% ({used:,}/{limit:,} chars)"

    @contextmanager
    def _locked(self, target: str):
        self.memory_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
        lock_path = self._path(target).with_suffix(".lock")
        fd = os.open(lock_path, os.O_CREAT | os.O_RDWR, 0o600)
        try:
            if fcntl is not None:
                _lock_unix(fd)
                yield
            elif msvcrt is not None:
                _lock_windows(fd)
                try:
                    yield
                finally:
                    os.lseek(fd, 0, os.SEEK_SET)
                    msvcrt.locking(fd, msvcrt.LK_UNLCK, 1)
            else:
                yield
        finally:
            os.close(fd)

    def _read_file(self, target: str, *, sanitize: bool = False) -> list[str]:
        path = self._path(target)
        try:
            raw = path.read_text(encoding="utf-8")
        except FileNotFoundError:
            return []
        entries = self._parse_entries(raw)
        if not sanitize:
            return entries
        # On load for prompt injection: rescan every entry and enforce char budget.
        limit = self._limit(target)
        safe: list[str] = []
        for e in entries:
            if _scan_memory_content(e) is not None:
                continue
            if self._char_count(safe + [e]) > limit:
                continue
            safe.append(e)
        return safe

    def _write_file(self, target: str, entries: list[str]) -> None:
        path = self._path(target)
        self.memory_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
        body = ENTRY_DELIMITER.join(entries) + ("\n" if entries else "")
        fd, tmp = tempfile.mkstemp(dir=self.memory_dir, prefix=path.name + ".", suffix=".tmp")
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as fh:
                fh.write(body)
            os.replace(tmp, path)
        except BaseException:
            Path(tmp).unlink(missing_ok=True)
            raise

    def load_from_disk(self) -> None:
        """Load MEMORY.md and USER.md from disk (rescanning & bounding) and freeze snapshot."""
        for target in ("memory", "user"):
            try:
                entries = self._read_file(target, sanitize=True)
            except (OSError, UnicodeDecodeError):
                entries = []
            self._set_entries(target, entries)
            self._snapshot[target] = self._render_block(target, entries)

    def _render_block(self, target: str, entries: list[str]) -> str:
        if not entries:
            return ""
        header = MEMORY_BLOCK_HEADERS[target]
        used = self._char_count(entries)
        limit = self._limit(target)
        pct = min(100, round(used * 100 / max(1, limit)))
        body = "\n".join(f"- {e}" for e in entries)
        return f"{header} [{pct}% — {used:,}/{limit:,} chars]\n{body}"

    def format_for_prompt(self, target: str = "memory") -> str:
        """Return the frozen snapshot captured at load_from_disk()."""
        return self._snapshot.get(target, "")

    def format_all_for_prompt(self) -> str:
        """Return combined frozen MEMORY + USER PROFILE blocks for the prompt."""
        blocks = [b for b in (self._snapshot.get("user", ""), self._snapshot.get("memory", "")) if b]
        return "\n\n".join(blocks)

    def entries(self, target: str = "memory") -> list[str]:
        """Return live on-disk entries for *target*."""
        try:
            rows = self._read_file(target, sanitize=True)
            self._set_entries(target, rows)
            return list(rows)
        except (OSError, UnicodeDecodeError):
            return list(self._entries_for(target))

    def _validate_target(self, target: str) -> str:
        t = (target or "memory").strip().lower()
        return "user" if t == "user" else "memory"

    def add(self, target: str, content: str) -> MemoryResult:
        target = self._validate_target(target)
        text = " ".join(_disk_text(str(content or "")).split()).strip()
        if not text:
            return MemoryResult(False, "content is required for memory add", target=target)
        if err := _scan_memory_content(text):
            return MemoryResult(False, err, target=target)
        try:
            with self._locked(target):
                entries = self._read_file(target)
                if text in entries:
                    self._set_entries(target, entries)
                    return MemoryResult(True, "already remembered", target=target, usage=self._usage(target, entries))
                candidate = entries + [text]
                if sep_err := _separator_error(candidate):
                    return MemoryResult(False, sep_err, target=target, usage=self._usage(target, entries))
                new_total = self._char_count(candidate)
                limit = self._limit(target)
                if new_total > limit:
                    need = new_total - limit
                    return MemoryResult(
                        False,
                        f"{target} memory full ({new_total:,}/{limit:,} chars); remove or shorten at least {need:,} chars first",
                        target=target,
                        entries=entries,
                        usage=self._usage(target, entries),
                    )
                self._write_file(target, candidate)
                self._set_entries(target, candidate)
                return MemoryResult(True, "saved to memory", target=target, usage=self._usage(target, candidate))
        except UnicodeDecodeError:
            return MemoryResult(False, f"{target} memory file is unreadable (invalid UTF-8)", target=target)

    def patch(self, target: str, old_text: str, new_text: str) -> MemoryResult:
        target = self._validate_target(target)
        old = _disk_text(str(old_text or "")).strip()
        new = " ".join(_disk_text(str(new_text or "")).split()).strip()
        if not old or not new:
            return MemoryResult(False, "patch requires both old_text and new_text", target=target)
        if err := _scan_memory_content(new):
            return MemoryResult(False, err, target=target)
        try:
            with self._locked(target):
                entries = self._read_file(target)
                idx, ambiguous = _find_unique_match(entries, old)
                if ambiguous:
                    return MemoryResult(
                        False,
                        "multiple entries match that substring; provide a more specific one",
                        target=target,
                        entries=entries,
                        usage=self._usage(target, entries),
                    )
                if idx is None:
                    return MemoryResult(
                        False,
                        "no entry matched that text",
                        target=target,
                        entries=entries,
                        usage=self._usage(target, entries),
                    )
                entry = entries[idx]
                updated = _replace_folded_span(entry, old, new)
                if updated is None:
                    return MemoryResult(
                        False,
                        "could not locate that span inside the matched entry",
                        target=target,
                        entries=entries,
                        usage=self._usage(target, entries),
                    )
                # Validate the FULL combined resulting entry (blocks split-token injection).
                if err := _scan_memory_content(updated):
                    return MemoryResult(False, err, target=target, usage=self._usage(target, entries))
                candidate = list(dict.fromkeys(entries[:idx] + [updated] + entries[idx + 1 :]))
                if sep_err := _separator_error(candidate):
                    return MemoryResult(False, sep_err, target=target, usage=self._usage(target, entries))
                new_total = self._char_count(candidate)
                limit = self._limit(target)
                if new_total > limit:
                    need = new_total - limit
                    return MemoryResult(
                        False,
                        f"{target} memory full ({new_total:,}/{limit:,} chars); free at least {need:,} chars first",
                        target=target,
                        entries=entries,
                        usage=self._usage(target, entries),
                    )
                self._write_file(target, candidate)
                self._set_entries(target, candidate)
                return MemoryResult(True, "updated memory entry", target=target, usage=self._usage(target, candidate))
        except UnicodeDecodeError:
            return MemoryResult(False, f"{target} memory file is unreadable (invalid UTF-8)", target=target)

    def remove(self, target: str, old_text: str) -> MemoryResult:
        target = self._validate_target(target)
        old = _disk_text(str(old_text or "")).strip()
        if not old:
            return MemoryResult(False, "remove requires old_text", target=target)
        try:
            with self._locked(target):
                entries = self._read_file(target)
                idx, ambiguous = _find_unique_match(entries, old)
                if ambiguous:
                    return MemoryResult(
                        False,
                        "multiple entries match that substring; provide a more specific one",
                        target=target,
                        entries=entries,
                        usage=self._usage(target, entries),
                    )
                if idx is None:
                    return MemoryResult(
                        False,
                        "no entry matched that text",
                        target=target,
                        entries=entries,
                        usage=self._usage(target, entries),
                    )
                candidate = entries[:idx] + entries[idx + 1 :]
                self._write_file(target, candidate)
                self._set_entries(target, candidate)
                return MemoryResult(True, "removed memory entry", target=target, usage=self._usage(target, candidate))
        except UnicodeDecodeError:
            return MemoryResult(False, f"{target} memory file is unreadable (invalid UTF-8)", target=target)

    def clear(self, target: str | None = None) -> None:
        targets = ("memory", "user") if target is None else (self._validate_target(target),)
        for t in targets:
            with self._locked(t):
                self._write_file(t, [])
                self._set_entries(t, [])
                self._snapshot[t] = ""
