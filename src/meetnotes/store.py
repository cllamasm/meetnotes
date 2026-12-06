"""SQLite state: one row per Vexa meeting, for idempotency and retries."""

from __future__ import annotations

import json
import sqlite3
import threading
from datetime import UTC, datetime
from pathlib import Path

STATUSES = ("processing", "done", "skipped", "failed", "pending_settle")

SCHEMA = """
CREATE TABLE IF NOT EXISTS meetings (
    meeting_id INTEGER PRIMARY KEY,
    status TEXT NOT NULL,
    attempts INTEGER NOT NULL DEFAULT 0,
    error TEXT,
    outputs_json TEXT NOT NULL DEFAULT '{}',
    notes_json TEXT,
    next_attempt_at TEXT,
    updated_at TEXT NOT NULL,
    warning TEXT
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

    @staticmethod
    def _row(row: sqlite3.Row | None) -> dict | None:
        if row is None:
            return None
        d = dict(row)
        d["outputs"] = json.loads(d.pop("outputs_json") or "{}")
        return d

    def get(self, meeting_id: int) -> dict | None:
        with self._lock:
            cur = self._db.execute("SELECT * FROM meetings WHERE meeting_id = ?", (meeting_id,))
            return self._row(cur.fetchone())

    def mark(self, meeting_id: int, status: str, error: str | None = None,
             outputs: dict | None = None, attempts_inc: bool = False,
             next_attempt_at: datetime | None = None, notes_json=_UNSET,
             attempts: int | None = None, warning=_UNSET) -> None:
        """Insert or update a meeting row. `outputs`/`notes_json`/`warning` are kept unless
        given."""
        if status not in STATUSES:
            raise ValueError(f"unknown status {status!r}")
        now = datetime.now(UTC).isoformat()
        nxt = next_attempt_at.isoformat() if next_attempt_at else None
        with self._lock, self._db:
            self._db.execute(
                "INSERT INTO meetings (meeting_id, status, updated_at) VALUES (?, ?, ?) "
                "ON CONFLICT(meeting_id) DO NOTHING",
                (meeting_id, status, now),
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
                f"UPDATE meetings SET {', '.join(sets)} WHERE meeting_id = ?",
                (*args, meeting_id),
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
