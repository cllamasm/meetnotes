"""Recordings sent by `meetnotes record`: their audio chunks, transcripts and state.

A recording (a "session") has two tracks, `mic` (you) and `system` (everyone else, from the
computer's audio output), each cut into chunks of about 30 seconds. Chunks are kept on disk
under the recordings folder and listed in the same SQLite file as the worker's state, so a
recording can be transcribed and processed again after any failure.

When a session is finished (or has received nothing for a while) and every chunk has been
transcribed, `load` builds a record in the shape of a Vexa transcript, which the worker
turns into notes like any Vexa meeting.
"""

from __future__ import annotations

import io
import json
import os
import re
import sqlite3
import threading
import wave
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from pathlib import Path

from meetnotes.vexa import parse_time

TRACKS = ("mic", "system")
OTHERS = "Others"
MAX_CHUNK_ATTEMPTS = 6
CHUNK_BACKOFF_SECONDS = 30
_UUID = re.compile(r"^[A-Za-z0-9-]{8,64}$")

SCHEMA = """
CREATE TABLE IF NOT EXISTS local_sessions (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    uuid TEXT NOT NULL UNIQUE,
    started_at TEXT NOT NULL,
    finished_at TEXT,
    last_chunk_at TEXT NOT NULL,
    title TEXT,
    language TEXT,
    speakers_json TEXT NOT NULL DEFAULT '{}',
    event_json TEXT,
    participants_json TEXT NOT NULL DEFAULT '[]'
);
CREATE TABLE IF NOT EXISTS local_chunks (
    session_id INTEGER NOT NULL REFERENCES local_sessions(id),
    track TEXT NOT NULL,
    idx INTEGER NOT NULL,
    offset_s REAL NOT NULL,
    duration_s REAL NOT NULL,
    path TEXT NOT NULL,
    status TEXT NOT NULL,
    attempts INTEGER NOT NULL DEFAULT 0,
    error TEXT,
    next_attempt_at TEXT,
    segments_json TEXT,
    language TEXT,
    PRIMARY KEY (session_id, track, idx)
);
"""


class SessionError(ValueError):
    """A request about a session is invalid (unknown session, bad track, bad audio...)."""


@dataclass
class Chunk:
    session_id: int
    session_uuid: str
    track: str
    idx: int
    offset: float
    duration: float
    path: Path
    language: str | None  # the session's language, if the recording asked for one
    attempts: int


def wav_duration(audio: bytes) -> float:
    """Seconds of audio in a WAV file; SessionError if it is not one."""
    try:
        with wave.open(io.BytesIO(audio)) as w:
            rate = w.getframerate()
            return w.getnframes() / rate if rate else 0.0
    except (wave.Error, EOFError) as exc:
        raise SessionError(f"chunk is not a WAV file: {exc}") from exc


def _iso(dt: datetime) -> str:
    return dt.astimezone(UTC).isoformat()


def build_record(local_id: int, started_at: datetime, ended_at: datetime | None,
                 chunks: list[dict], speakers: dict, language: str | None = None,
                 title: str | None = None, event: dict | None = None) -> dict:
    """A transcript record in Vexa's shape from transcribed chunks of both tracks.

    `chunks` are {"track", "offset", "duration", "segments", "language"}; segment times are
    relative to their chunk and become relative to the recording. The tracks are merged in
    time order. A title (from `record --title`, or later from a calendar event) is stored the
    way Vexa stores calendar titles, so it is final and Claude does not replace it."""
    order = {t: i for i, t in enumerate(TRACKS)}
    keyed = []
    end = 0.0
    for c in chunks:
        end = max(end, c["offset"] + c["duration"])
        speaker = speakers.get(c["track"]) or (OTHERS if c["track"] == "system" else "Me")
        for s in c.get("segments") or []:
            seg = {
                "start": round(c["offset"] + float(s["start"]), 3),
                "end": round(c["offset"] + float(s["end"]), 3),
                "text": s["text"],
                "speaker": speaker,
                "completed": True,
            }
            if c.get("language") or language:
                seg["language"] = c.get("language") or language
            keyed.append(((seg["start"], order.get(c["track"], 9)), seg))
    segments = [seg for _, seg in sorted(keyed, key=lambda k: k[0])]
    last_audio = started_at + timedelta(seconds=end)
    ended_at = max(ended_at, last_audio) if ended_at else last_audio
    record = {
        "id": local_id,
        "source": "local",
        "platform": None,
        "native_meeting_id": None,
        "constructed_meeting_url": None,
        "status": "completed",
        "start_time": _iso(started_at),
        "end_time": _iso(ended_at),
        "segments": segments,
    }
    event = dict(event or {})
    if title:
        event["summary"] = title
    if event.get("summary"):
        record["data"] = {"calendar_sources": [{"source": "meetnotes-record", "event": event}]}
    return record


class LocalSessions:
    def __init__(self, db_path: Path, recordings_dir: Path, idle_minutes: int = 30):
        db_path = Path(db_path)
        if str(db_path) != ":memory:":
            db_path.parent.mkdir(parents=True, exist_ok=True)
        self.dir = Path(recordings_dir)
        self.idle = timedelta(minutes=idle_minutes)
        self._lock = threading.Lock()
        self._db = sqlite3.connect(str(db_path), check_same_thread=False, timeout=30)
        self._db.row_factory = sqlite3.Row
        with self._db:
            self._db.executescript(SCHEMA)

    def close(self) -> None:
        self._db.close()

    # -- sessions --------------------------------------------------------------------

    def _session(self, uuid: str) -> sqlite3.Row:
        row = self._db.execute("SELECT * FROM local_sessions WHERE uuid = ?", (uuid,)).fetchone()
        if row is None:
            raise SessionError(f"unknown session {uuid}")
        return row

    def create(self, uuid: str, started_at: datetime, title: str | None = None,
               language: str | None = None, speakers: dict | None = None,
               event: dict | None = None, participants: list | None = None) -> int:
        """Create a session (or return the id of the one with this uuid: idempotent)."""
        if not _UUID.match(uuid or ""):
            raise SessionError("session id must be 8-64 letters, digits or dashes")
        speakers = {k: str(v) for k, v in (speakers or {}).items() if k in TRACKS and v}
        with self._lock, self._db:
            self._db.execute(
                "INSERT INTO local_sessions (uuid, started_at, last_chunk_at, title, language, "
                "speakers_json, event_json, participants_json) VALUES (?, ?, ?, ?, ?, ?, ?, ?) "
                "ON CONFLICT(uuid) DO NOTHING",
                (uuid, _iso(started_at), _iso(datetime.now(UTC)), title or None,
                 language or None, json.dumps(speakers),
                 json.dumps(event) if event else None, json.dumps(participants or [])),
            )
            return self._session(uuid)["id"]

    def finish(self, uuid: str, ended_at: datetime) -> int:
        with self._lock, self._db:
            row = self._session(uuid)
            if row["finished_at"] is None:
                self._db.execute("UPDATE local_sessions SET finished_at = ? WHERE id = ?",
                                 (_iso(ended_at), row["id"]))
            return row["id"]

    def summary(self, uuid: str) -> dict:
        with self._lock:
            row = self._session(uuid)
            counts = dict(self._db.execute(
                "SELECT status, COUNT(*) FROM local_chunks WHERE session_id = ? GROUP BY status",
                (row["id"],)).fetchall())
        return {"local_id": row["id"], "finished": row["finished_at"] is not None,
                "chunks": counts}

    # -- chunks ----------------------------------------------------------------------

    def add_chunk(self, uuid: str, track: str, idx: int, offset: float, audio: bytes,
                  silent: bool = False) -> tuple[int, bool]:
        """Keep one chunk. Idempotent: a chunk already received is left as it is.
        Returns (local id, whether it was new)."""
        if track not in TRACKS:
            raise SessionError(f"unknown track {track!r} (use {' or '.join(TRACKS)})")
        if idx < 0 or offset < 0:
            raise SessionError("chunk index and offset must not be negative")
        with self._lock:
            row = self._session(uuid)
            duration = wav_duration(audio)
            known = self._db.execute(
                "SELECT 1 FROM local_chunks WHERE session_id = ? AND track = ? AND idx = ?",
                (row["id"], track, idx)).fetchone()
            if known:
                return row["id"], False
            folder = self.dir / uuid
            folder.mkdir(parents=True, exist_ok=True)
            path = folder / f"{track}-{idx:05d}.wav"
            tmp = path.with_suffix(".wav.tmp")
            tmp.write_bytes(audio)
            os.replace(tmp, path)
            with self._db:
                self._db.execute(
                    "INSERT INTO local_chunks (session_id, track, idx, offset_s, duration_s, "
                    "path, status) VALUES (?, ?, ?, ?, ?, ?, ?)",
                    (row["id"], track, idx, offset, duration, str(path),
                     "silent" if silent else "pending"),
                )
                self._db.execute("UPDATE local_sessions SET last_chunk_at = ? WHERE id = ?",
                                 (_iso(datetime.now(UTC)), row["id"]))
            return row["id"], True

    def pending_chunks(self, now: datetime, limit: int = 20) -> list[Chunk]:
        """Chunks waiting to be transcribed (oldest first), skipping those backing off."""
        with self._lock:
            rows = self._db.execute(
                "SELECT c.*, s.uuid, s.language AS session_language FROM local_chunks c "
                "JOIN local_sessions s ON s.id = c.session_id "
                "WHERE c.status = 'pending' AND (c.next_attempt_at IS NULL "
                "OR c.next_attempt_at <= ?) ORDER BY c.session_id, c.offset_s, c.track LIMIT ?",
                (_iso(now), limit)).fetchall()
        return [Chunk(r["session_id"], r["uuid"], r["track"], r["idx"], r["offset_s"],
                      r["duration_s"], Path(r["path"]), r["session_language"], r["attempts"])
                for r in rows]

    def save_transcript(self, chunk: Chunk, segments: list[dict],
                        language: str | None) -> None:
        with self._lock, self._db:
            self._db.execute(
                "UPDATE local_chunks SET status = 'done', segments_json = ?, language = ?, "
                "error = NULL, next_attempt_at = NULL "
                "WHERE session_id = ? AND track = ? AND idx = ?",
                (json.dumps(segments), language, chunk.session_id, chunk.track, chunk.idx))

    def chunk_failed(self, chunk: Chunk, error: str, retryable: bool, now: datetime) -> str:
        """Record a failed transcription; returns the chunk's new status."""
        attempts = chunk.attempts + 1
        give_up = not retryable or attempts >= MAX_CHUNK_ATTEMPTS
        status = "failed" if give_up else "pending"
        nxt = None if give_up else _iso(now + timedelta(
            seconds=CHUNK_BACKOFF_SECONDS * 2 ** (attempts - 1)))
        with self._lock, self._db:
            self._db.execute(
                "UPDATE local_chunks SET status = ?, attempts = ?, error = ?, "
                "next_attempt_at = ? WHERE session_id = ? AND track = ? AND idx = ?",
                (status, attempts, error[:500], nxt, chunk.session_id, chunk.track, chunk.idx))
        return status

    # -- what the worker asks --------------------------------------------------------

    def ready(self, now: datetime) -> list[int]:
        """Sessions that ended (finished, or no chunk for `idle_minutes`) with every chunk
        transcribed, or given up on."""
        idle_since = _iso(now - self.idle)
        with self._lock:
            rows = self._db.execute(
                "SELECT s.id FROM local_sessions s WHERE "
                "(s.finished_at IS NOT NULL OR s.last_chunk_at <= ?) AND NOT EXISTS ("
                "SELECT 1 FROM local_chunks c WHERE c.session_id = s.id "
                "AND c.status = 'pending') ORDER BY s.id",
                (idle_since,)).fetchall()
        return [r["id"] for r in rows]

    def load(self, local_id: int) -> tuple[dict, list[dict]]:
        with self._lock:
            s = self._db.execute("SELECT * FROM local_sessions WHERE id = ?",
                                 (local_id,)).fetchone()
            if s is None:
                raise SessionError(f"no local recording {local_id}")
            rows = self._db.execute(
                "SELECT * FROM local_chunks WHERE session_id = ? ORDER BY offset_s, track",
                (local_id,)).fetchall()
        pending = sum(1 for r in rows if r["status"] == "pending")
        if pending:
            raise RuntimeError(f"{pending} chunks of this recording are still being "
                               "transcribed; try again in a few minutes.")
        chunks = [{"track": r["track"], "offset": r["offset_s"], "duration": r["duration_s"],
                   "segments": json.loads(r["segments_json"] or "[]"),
                   "language": r["language"]} for r in rows]
        started = parse_time(s["started_at"])
        ended = parse_time(s["finished_at"])
        record = build_record(local_id, started, ended, chunks,
                              json.loads(s["speakers_json"] or "{}"), s["language"],
                              s["title"], json.loads(s["event_json"]) if s["event_json"] else None)
        return record, json.loads(s["participants_json"] or "[]")
