"""Hermes-derived persistent episodic session store (SQLite + FTS5).

Persists every Freefall/Kite run incrementally in ``<data_dir>/context.sqlite``:
- ``start_run`` creates a ``running`` episode immediately so crashes or abrupt
  closes never lose the active run.
- ``append_step`` persists sanitized actions and refusals as each turn completes.
- On startup, ``recover_interrupted`` marks any orphaned ``running`` episodes as
  ``interrupted`` so the next run knows what was happening when Kite closed.
- Linked corrections: a correction run records ``linked_run_id`` pointing to the
  prior failed/interrupted run; when verified ``done``, the prior run is marked
  ``superseded_by`` so future recall surfaces the verified fix.
- Scoped retrieval: filters out ``dry-run`` from real acting modes and respects
  Private-mode ``target_app`` boundaries.
"""

from __future__ import annotations

import os
import re
import sqlite3
import sys
import time
from dataclasses import dataclass
from pathlib import Path

DB_FILE = "context.sqlite"
DEFAULT_RETENTION_RUNS = 500
SQLITE_TIMEOUT_S = 1.0

_SCHEMA = """
CREATE TABLE IF NOT EXISTS runs (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  session_id TEXT NOT NULL DEFAULT '',
  started_at REAL NOT NULL,
  ended_at REAL NOT NULL,
  mode TEXT NOT NULL DEFAULT '',
  platform TEXT NOT NULL DEFAULT '',
  app TEXT NOT NULL DEFAULT '',
  target_app TEXT NOT NULL DEFAULT '',
  origin TEXT NOT NULL DEFAULT 'user',
  task TEXT NOT NULL,
  status TEXT NOT NULL,
  summary TEXT NOT NULL DEFAULT '',
  error TEXT NOT NULL DEFAULT '',
  takeovers INTEGER NOT NULL DEFAULT 0,
  turns INTEGER NOT NULL DEFAULT 0,
  commands INTEGER NOT NULL DEFAULT 0,
  lesson TEXT NOT NULL DEFAULT '',
  linked_run_id INTEGER,
  superseded_by INTEGER,
  owner_pid INTEGER NOT NULL DEFAULT 0
);
CREATE INDEX IF NOT EXISTS idx_runs_ended ON runs(ended_at DESC);
CREATE INDEX IF NOT EXISTS idx_runs_app ON runs(app, ended_at DESC);
CREATE INDEX IF NOT EXISTS idx_runs_status ON runs(status);

CREATE TABLE IF NOT EXISTS run_steps (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  run_id INTEGER NOT NULL REFERENCES runs(id) ON DELETE CASCADE,
  turn INTEGER NOT NULL,
  actions TEXT NOT NULL DEFAULT '',
  refusals TEXT NOT NULL DEFAULT '',
  feedback TEXT NOT NULL DEFAULT '',
  UNIQUE(run_id, turn)
);
CREATE INDEX IF NOT EXISTS idx_run_steps_run ON run_steps(run_id, turn);
"""

_FTS_SCHEMA = """
CREATE VIRTUAL TABLE IF NOT EXISTS runs_fts USING fts5(
  task,
  app,
  summary,
  error,
  lesson,
  content='runs',
  content_rowid='id',
  tokenize='porter unicode61'
);
CREATE TRIGGER IF NOT EXISTS runs_ai AFTER INSERT ON runs BEGIN
  INSERT INTO runs_fts(rowid, task, app, summary, error, lesson)
  VALUES (new.id, new.task, new.app, new.summary, new.error, new.lesson);
END;
CREATE TRIGGER IF NOT EXISTS runs_ad AFTER DELETE ON runs BEGIN
  INSERT INTO runs_fts(runs_fts, rowid, task, app, summary, error, lesson)
  VALUES ('delete', old.id, old.task, old.app, old.summary, old.error, old.lesson);
END;
CREATE TRIGGER IF NOT EXISTS runs_au AFTER UPDATE ON runs BEGIN
  INSERT INTO runs_fts(runs_fts, rowid, task, app, summary, error, lesson)
  VALUES ('delete', old.id, old.task, old.app, old.summary, old.error, old.lesson);
  INSERT INTO runs_fts(rowid, task, app, summary, error, lesson)
  VALUES (new.id, new.task, new.app, new.summary, new.error, new.lesson);
END;
"""

_STOPWORDS = frozenset(
    {
        "a", "an", "and", "are", "as", "at", "be", "but", "by", "can", "do",
        "for", "from", "get", "go", "have", "i", "if", "in", "into", "is",
        "it", "its", "just", "me", "my", "no", "not", "now", "of", "on", "or",
        "please", "so", "that", "the", "their", "them", "then", "there", "this",
        "to", "up", "use", "was", "we", "what", "when", "where", "with", "you",
        "your",
    }
)

_MIGRATION_COLS = (
    ("platform", "TEXT NOT NULL DEFAULT ''"),
    ("target_app", "TEXT NOT NULL DEFAULT ''"),
    ("origin", "TEXT NOT NULL DEFAULT 'user'"),
    ("linked_run_id", "INTEGER"),
    ("superseded_by", "INTEGER"),
    ("owner_pid", "INTEGER NOT NULL DEFAULT 0"),
)


def _pid_alive(pid: int) -> bool:
    if pid <= 0:
        return False
    if pid == os.getpid():
        return True
    if sys.platform == "win32":
        import ctypes

        PROCESS_QUERY_LIMITED_INFORMATION = 0x1000
        STILL_ACTIVE = 259
        ERROR_ACCESS_DENIED = 5
        kernel32 = ctypes.windll.kernel32
        handle = kernel32.OpenProcess(PROCESS_QUERY_LIMITED_INFORMATION, False, int(pid))
        if not handle:
            return kernel32.GetLastError() == ERROR_ACCESS_DENIED
        try:
            code = ctypes.c_ulong(0)
            if not kernel32.GetExitCodeProcess(handle, ctypes.byref(code)):
                return True
            return code.value == STILL_ACTIVE
        finally:
            kernel32.CloseHandle(handle)
    try:
        os.kill(pid, 0)
        return True
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    except OSError:
        return False


@dataclass(frozen=True)
class RunRecord:
    id: int
    session_id: str
    started_at: float
    ended_at: float
    mode: str
    platform: str
    app: str
    target_app: str
    origin: str
    task: str
    status: str
    summary: str
    error: str
    takeovers: int
    turns: int
    commands: int
    lesson: str
    linked_run_id: int | None = None
    superseded_by: int | None = None

    @property
    def failed(self) -> bool:
        return self.status not in ("done", "asked") or self.takeovers > 0


def _fts_query(text: str, app: str = "") -> str:
    """Build a safe OR-joined FTS5 query supporting Latin & non-Latin scripts."""
    raw = f"{text} {app}".lower()
    tokens = [w for w in re.findall(r"[^\W_]{2,}", raw, re.UNICODE) if w not in _STOPWORDS]
    unique = list(dict.fromkeys(tokens))[:10]
    if not unique:
        return ""
    return " OR ".join(f'"{t}"' for t in unique)


def _row_to_record(r: tuple) -> RunRecord:
    return RunRecord(
        id=r[0],
        session_id=r[1],
        started_at=r[2],
        ended_at=r[3],
        mode=r[4],
        platform=r[5],
        app=r[6],
        target_app=r[7],
        origin=r[8],
        task=r[9],
        status=r[10],
        summary=r[11],
        error=r[12],
        takeovers=r[13],
        turns=r[14],
        commands=r[15],
        lesson=r[16],
        linked_run_id=r[17],
        superseded_by=r[18],
    )


_COLS = (
    "id, session_id, started_at, ended_at, mode, platform, app, target_app, origin, "
    "task, status, summary, error, takeovers, turns, commands, lesson, linked_run_id, superseded_by"
)


class SessionStore:
    """Persistent SQLite + FTS5 store of past runs and steps."""

    def __init__(self, path: str | Path = ":memory:", *, retention_runs: int = DEFAULT_RETENTION_RUNS):
        self.path = str(path)
        self.retention_runs = max(20, int(retention_runs))
        in_memory = self.path == ":memory:"
        if not in_memory:
            Path(self.path).expanduser().parent.mkdir(mode=0o700, parents=True, exist_ok=True)
            self.path = str(Path(self.path).expanduser())
        self.db = sqlite3.connect(self.path, timeout=SQLITE_TIMEOUT_S)
        self.db.execute("PRAGMA foreign_keys = ON")
        self.db.execute(f"PRAGMA busy_timeout = {int(SQLITE_TIMEOUT_S * 1000)}")
        if not in_memory:
            try:
                self.db.execute("PRAGMA journal_mode = WAL")
            except sqlite3.Error:
                pass
        self.db.executescript(_SCHEMA)
        self._migrate()
        self._fts = False
        try:
            self.db.executescript(_FTS_SCHEMA)
            self._fts = True
        except sqlite3.Error:
            self._fts = False
        self.recover_interrupted()

    def _migrate(self) -> None:
        existing = {r[1] for r in self.db.execute("PRAGMA table_info(runs)").fetchall()}
        for col, ddl in _MIGRATION_COLS:
            if col not in existing:
                self.db.execute(f"ALTER TABLE runs ADD COLUMN {col} {ddl}")
        # Ensure idempotent step upserts even on pre-existing DBs.
        self.db.execute(
            """
            DELETE FROM run_steps
            WHERE id NOT IN (
                SELECT MAX(id) FROM run_steps GROUP BY run_id, turn
            )
            """
        )
        self.db.execute("CREATE UNIQUE INDEX IF NOT EXISTS idx_run_steps_unique ON run_steps(run_id, turn)")
        self.db.commit()

    def recover_interrupted(self, *, include_current_pid: bool = False) -> int:
        """Mark orphaned ``running`` episodes whose owning PID is no longer alive as interrupted.

        Opening a second connection (or running CLI ``freefall memory show``)
        never clobbers an active run belonging to a live process.
        """
        rows = self.db.execute("SELECT id, owner_pid FROM runs WHERE status = 'running'").fetchall()
        stale_ids = [
            rid
            for rid, pid in rows
            if pid <= 0 or (include_current_pid and pid == os.getpid()) or not _pid_alive(pid)
        ]
        if not stale_ids:
            return 0
        qs = ",".join("?" for _ in stale_ids)
        with self.db:
            cur = self.db.execute(
                f"""
                UPDATE runs
                SET status = 'interrupted',
                    lesson = CASE
                        WHEN lesson = '' THEN 'Process closed or crashed mid-run; inspect last recorded step before retrying'
                        ELSE lesson
                    END
                WHERE id IN ({qs}) AND status = 'running'
                """,
                stale_ids,
            )
            return int(cur.rowcount or 0)

    @classmethod
    def in_data_dir(cls, data_dir: str | Path, *, retention_runs: int = DEFAULT_RETENTION_RUNS) -> SessionStore:
        return cls(Path(data_dir).expanduser() / DB_FILE, retention_runs=retention_runs)

    def close(self) -> None:
        self.db.close()

    def start_run(
        self,
        *,
        task: str,
        mode: str = "",
        platform: str = "",
        app: str = "",
        target_app: str = "",
        origin: str = "user",
        session_id: str = "",
        started_at: float | None = None,
        linked_run_id: int | None = None,
        owner_pid: int | None = None,
    ) -> int:
        """Insert a ``running`` episode immediately so crashes/cancels retain it."""
        now = time.time() if started_at is None else float(started_at)
        pid = os.getpid() if owner_pid is None else int(owner_pid)
        with self.db:
            cur = self.db.execute(
                """
                INSERT INTO runs (
                    session_id, started_at, ended_at, mode, platform, app, target_app,
                    origin, task, status, linked_run_id, owner_pid
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, 'running', ?, ?)
                """,
                (
                    session_id[:64],
                    now,
                    now,
                    mode[:32],
                    platform[:32],
                    app[:128],
                    target_app[:128],
                    origin[:16],
                    task[:500],
                    linked_run_id,
                    pid,
                ),
            )
            return int(cur.lastrowid)

    def update_task(self, run_id: int, task: str) -> None:
        with self.db:
            self.db.execute("UPDATE runs SET task = ? WHERE id = ?", (task[:500], run_id))

    def append_step(
        self,
        run_id: int,
        *,
        turn: int,
        actions: str = "",
        refusals: str = "",
        feedback: str = "",
        app: str = "",
    ) -> None:
        """Idempotent upsert of one turn's sanitized actions/refusals/feedback."""
        with self.db:
            self.db.execute(
                """
                INSERT INTO run_steps (run_id, turn, actions, refusals, feedback)
                VALUES (?, ?, ?, ?, ?)
                ON CONFLICT(run_id, turn) DO UPDATE SET
                    actions = excluded.actions,
                    refusals = excluded.refusals,
                    feedback = excluded.feedback
                """,
                (run_id, int(turn), actions[:400], refusals[:400], feedback[:400]),
            )
            if app:
                self.db.execute(
                    "UPDATE runs SET app = CASE WHEN app = '' THEN ? ELSE app END, ended_at = ? WHERE id = ?",
                    (app[:128], time.time(), run_id),
                )

    def finish_run(
        self,
        run_id: int,
        *,
        status: str,
        summary: str = "",
        error: str = "",
        takeovers: int = 0,
        turns: int = 0,
        commands: int = 0,
        lesson: str = "",
        app: str = "",
        ended_at: float | None = None,
        linked_run_id: int | None = None,
    ) -> None:
        now = time.time() if ended_at is None else float(ended_at)
        with self.db:
            self.db.execute(
                """
                UPDATE runs
                SET ended_at = ?,
                    status = ?,
                    summary = ?,
                    error = ?,
                    takeovers = ?,
                    turns = ?,
                    commands = ?,
                    lesson = ?,
                    app = CASE WHEN ? != '' THEN ? ELSE app END
                WHERE id = ?
                """,
                (
                    now,
                    status[:32],
                    summary[:500],
                    error[:500],
                    int(takeovers),
                    int(turns),
                    int(commands),
                    lesson[:600],
                    app[:128],
                    app[:128],
                    run_id,
                ),
            )
            if linked_run_id is not None and status == "done":
                self.db.execute(
                    "UPDATE runs SET superseded_by = ? WHERE id = ?",
                    (run_id, linked_run_id),
                )
            self._prune_old()

    def record_run(
        self,
        *,
        task: str,
        status: str,
        summary: str = "",
        error: str = "",
        mode: str = "",
        platform: str = "",
        app: str = "",
        target_app: str = "",
        origin: str = "user",
        session_id: str = "",
        started_at: float | None = None,
        ended_at: float | None = None,
        takeovers: int = 0,
        turns: int = 0,
        commands: int = 0,
        lesson: str = "",
        linked_run_id: int | None = None,
        steps: list[tuple[int, str, str, str]] | None = None,
    ) -> int:
        """One-shot insert for a finished run (convenience helper & tests)."""
        run_id = self.start_run(
            task=task,
            mode=mode,
            platform=platform,
            app=app,
            target_app=target_app,
            origin=origin,
            session_id=session_id,
            started_at=started_at,
            linked_run_id=linked_run_id,
        )
        for t, a, r, f in steps or []:
            self.append_step(run_id, turn=t, actions=a, refusals=r, feedback=f)
        self.finish_run(
            run_id,
            status=status,
            summary=summary,
            error=error,
            takeovers=takeovers,
            turns=turns,
            commands=commands,
            lesson=lesson,
            app=app,
            ended_at=ended_at,
            linked_run_id=linked_run_id,
        )
        return run_id

    def _prune_old(self) -> None:
        self.db.execute(
            """
            DELETE FROM runs WHERE id NOT IN (
                SELECT id FROM runs ORDER BY ended_at DESC, id DESC LIMIT ?
            )
            """,
            (self.retention_runs,),
        )

    def get(
        self,
        run_id: int,
        *,
        exclude_modes: tuple[str, ...] = (),
        target_app: str = "",
        platform: str = "",
    ) -> RunRecord | None:
        clauses, params = self._scope_clauses(
            exclude_modes=exclude_modes,
            target_app=target_app,
            platform=platform,
            include_running=True,
        )
        clauses.insert(0, "id = ?")
        params.insert(0, run_id)
        r = self.db.execute(f"SELECT {_COLS} FROM runs WHERE {' AND '.join(clauses)}", params).fetchone()
        return _row_to_record(r) if r else None

    def _scope_clauses(
        self,
        *,
        alias: str = "",
        exclude_modes: tuple[str, ...] = (),
        target_app: str = "",
        platform: str = "",
        include_running: bool = False,
    ) -> tuple[list[str], list]:
        p = f"{alias}." if alias else ""
        clauses: list[str] = []
        params: list = []
        if not include_running:
            clauses.append(f"{p}status != 'running'")
        if exclude_modes:
            qs = ",".join("?" for _ in exclude_modes)
            clauses.append(f"{p}mode NOT IN ({qs})")
            params.extend(exclude_modes)
        if target_app:
            # Strict Private mode: only recall episodes captured inside this exact target_app
            # (never pull screen-wide episodes with target_app='').
            clauses.append(f"lower({p}target_app) = lower(?)")
            params.append(target_app)
        if platform:
            clauses.append(f"({p}platform = '' OR lower({p}platform) = lower(?))")
            params.append(platform)
        return clauses, params

    def recent(
        self,
        limit: int = 5,
        *,
        app: str | None = None,
        exclude_modes: tuple[str, ...] = (),
        target_app: str = "",
        platform: str = "",
    ) -> list[RunRecord]:
        """Most recent finished runs, returned oldest-first."""
        clauses, params = self._scope_clauses(
            exclude_modes=exclude_modes,
            target_app=target_app,
            platform=platform,
        )
        if app:
            clauses.append("lower(app) = lower(?)")
            params.append(app)
        where = ("WHERE " + " AND ".join(clauses)) if clauses else ""
        params.append(limit)
        rows = self.db.execute(
            f"SELECT {_COLS} FROM runs {where} ORDER BY ended_at DESC, id DESC LIMIT ?",
            params,
        ).fetchall()
        return [_row_to_record(r) for r in reversed(rows)]

    def last_run(self, **scope) -> RunRecord | None:
        rows = self.recent(1, **scope)
        return rows[-1] if rows else None

    def steps_for(self, run_id: int) -> list[tuple[int, str, str, str]]:
        rows = self.db.execute(
            "SELECT turn, actions, refusals, feedback FROM run_steps WHERE run_id = ? ORDER BY turn, id",
            (run_id,),
        ).fetchall()
        return [(r[0], r[1], r[2], r[3]) for r in rows]

    def search(
        self,
        query: str,
        *,
        app: str = "",
        limit: int = 5,
        exclude_ids: set[int] | None = None,
        exclude_modes: tuple[str, ...] = (),
        target_app: str = "",
        platform: str = "",
    ) -> list[RunRecord]:
        """BM25 FTS5 search over past runs (multilingual; LIKE fallback)."""
        exclude = exclude_ids or set()
        fts_q = _fts_query(query, app)
        if not fts_q:
            return []
        clauses, scope_params = self._scope_clauses(
            alias="r",
            exclude_modes=exclude_modes,
            target_app=target_app,
            platform=platform,
        )
        where_extra = (" AND " + " AND ".join(clauses)) if clauses else ""
        rows: list[tuple] = []
        if self._fts:
            try:
                rows = self.db.execute(
                    f"""
                    SELECT r.{_COLS.replace(', ', ', r.')}
                    FROM runs_fts f
                    JOIN runs r ON r.id = f.rowid
                    WHERE runs_fts MATCH ? {where_extra}
                    ORDER BY
                        CASE WHEN r.superseded_by IS NULL THEN 0 ELSE 1 END,
                        bm25(runs_fts, 3.0, 2.0, 1.5, 2.0, 3.0),
                        r.ended_at DESC
                    LIMIT ?
                    """,
                    [fts_q, *scope_params, limit + len(exclude) + 5],
                ).fetchall()
            except sqlite3.Error:
                rows = []
        if not rows:
            tokens = [w for w in re.findall(r"[^\W_]{2,}", query.lower(), re.UNICODE) if w not in _STOPWORDS][:4]
            if not tokens:
                return []
            c2, p2 = self._scope_clauses(
                exclude_modes=exclude_modes,
                target_app=target_app,
                platform=platform,
            )
            like_clauses = " OR ".join(
                "(lower(task) LIKE ? OR lower(lesson) LIKE ? OR lower(summary) LIKE ?)" for _ in tokens
            )
            c2.append(f"({like_clauses})")
            for tok in tokens:
                like = f"%{tok}%"
                p2.extend([like, like, like])
            p2.append(limit + len(exclude) + 5)
            rows = self.db.execute(
                f"SELECT {_COLS} FROM runs WHERE {' AND '.join(c2)} ORDER BY ended_at DESC, id DESC LIMIT ?",
                p2,
            ).fetchall()
        out = []
        for r in rows:
            rec = _row_to_record(r)
            if rec.id not in exclude:
                out.append(rec)
                if len(out) >= limit:
                    break
        return out

    def clear(self) -> None:
        with self.db:
            self.db.execute("DELETE FROM run_steps")
            self.db.execute("DELETE FROM runs")
