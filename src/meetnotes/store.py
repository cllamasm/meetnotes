"""SQLite state: one row per meeting, for idempotency and retries.

A meeting is identified by its source and its id within that source: `vexa` meetings use
Vexa's id, `local` recordings (`meetnotes record`) the id given by the ingest endpoint."""

from __future__ import annotations

import json
import sqlite3
import threading
from datetime import UTC, datetime
from pathlib import Path

STATUSES = ("processing", "done", "skipped", "failed", "pending_settle")
SOURCES = ("vexa", "local")

SCHEMA = """
CREATE TABLE IF NOT EXISTS meetings (
    source TEXT NOT NULL DEFAULT 'vexa',
    meeting_id INTEGER NOT NULL,
    status TEXT NOT NULL,
    attempts INTEGER NOT NULL DEFAULT 0,
    error TEXT,
    outputs_json TEXT NOT NULL DEFAULT '{}',
    notes_json TEXT,
    next_attempt_at TEXT,
    updated_at TEXT NOT NULL,
    warning TEXT,
    PRIMARY KEY (source, meeting_id)
);
CREATE TABLE IF NOT EXISTS meta (key TEXT PRIMARY KEY, value TEXT);
"""

_UNSET = object()


class Store:
    def __init__(self, path: Path):
        path = Path(path)
        if path.parent and str(path) != ":memory:":
            path.parent.mkdir(parents=True, exist_ok=True)
        self._lock = threading.Lock()
        self._db = sqlite3.connect(str(path), check_same_thread=False)
        self._db.row_factory = sqlite3.Row
        with self._db:
            self._db.executescript(SCHEMA)
            columns = {r["name"] for r in self._db.execute("PRAGMA table_info(meetings)")}
            if "warning" not in columns:  # databases created before warnings existed
                self._db.execute("ALTER TABLE meetings ADD COLUMN warning TEXT")
            if "source" not in columns:  # databases created before local recordings
                self._add_source_column()

    def _add_source_column(self) -> None:
        """Rebuild `meetings` with (source, meeting_id) as its key; old rows are Vexa's.
        (SQLite cannot change a table's primary key in place.)"""
        cols = ("meeting_id, status, attempts, error, outputs_json, notes_json, "
                "next_attempt_at, updated_at, warning")
        self._db.execute("ALTER TABLE meetings RENAME TO meetings_before_source")
        self._db.executescript(SCHEMA)
        self._db.execute(
            f"INSERT INTO meetings (source, {cols}) "
            f"SELECT 'vexa', {cols} FROM meetings_before_source"
        )
        self._db.execute("DROP TABLE meetings_before_source")

    @staticmethod
    def _row(row: sqlite3.Row | None) -> dict | None:
        if row is None:
            return None
        d = dict(row)
        d["outputs"] = json.loads(d.pop("outputs_json") or "{}")
        return d

    def get(self, meeting_id: int, source: str = "vexa") -> dict | None:
        with self._lock:
            cur = self._db.execute(
                "SELECT * FROM meetings WHERE source = ? AND meeting_id = ?", (source, meeting_id)
            )
            return self._row(cur.fetchone())

    def mark(self, meeting_id: int, status: str, error: str | None = None,
             outputs: dict | None = None, attempts_inc: bool = False,
             next_attempt_at: datetime | None = None, notes_json=_UNSET,
             attempts: int | None = None, warning=_UNSET, source: str = "vexa") -> None:
        """Insert or update a meeting row. `outputs`/`notes_json`/`warning` are kept unless
        given."""
        if status not in STATUSES:
            raise ValueError(f"unknown status {status!r}")
        if source not in SOURCES:
            raise ValueError(f"unknown source {source!r}")
        now = datetime.now(UTC).isoformat()
        nxt = next_attempt_at.isoformat() if next_attempt_at else None
        with self._lock, self._db:
            self._db.execute(
                "INSERT INTO meetings (source, meeting_id, status, updated_at) "
                "VALUES (?, ?, ?, ?) ON CONFLICT(source, meeting_id) DO NOTHING",
                (source, meeting_id, status, now),
            )
            sets = ["status = ?", "error = ?", "next_attempt_at = ?", "updated_at = ?"]
            args: list = [status, error, nxt, now]
            if outputs is not None:
                sets.append("outputs_json = ?")
                args.append(json.dumps(outputs))
            if notes_json is not _UNSET:
                sets.append("notes_json = ?")
                args.append(notes_json)
            if warning is not _UNSET:
                sets.append("warning = ?")
                args.append(warning)
            if attempts is not None:
                sets.append("attempts = ?")
                args.append(attempts)
            elif attempts_inc:
                sets.append("attempts = attempts + 1")
            self._db.execute(
                f"UPDATE meetings SET {', '.join(sets)} WHERE source = ? AND meeting_id = ?",
                (*args, source, meeting_id),
            )

    def recent(self, limit: int = 20) -> list[dict]:
        with self._lock:
            cur = self._db.execute(
                "SELECT * FROM meetings ORDER BY updated_at DESC, meeting_id DESC LIMIT ?",
                (limit,),
            )
            return [self._row(r) for r in cur.fetchall()]

    def get_meta(self, key: str) -> str | None:
        with self._lock:
            row = self._db.execute("SELECT value FROM meta WHERE key = ?", (key,)).fetchone()
            return row["value"] if row else None

    def set_meta(self, key: str, value: str) -> None:
        with self._lock, self._db:
            self._db.execute(
                "INSERT INTO meta (key, value) VALUES (?, ?) "
                "ON CONFLICT(key) DO UPDATE SET value = excluded.value",
                (key, value),
            )

    def close(self) -> None:
        self._db.close()
