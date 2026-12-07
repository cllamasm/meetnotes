from datetime import UTC, datetime, timedelta

import pytest
from audio import wav

from meetnotes.local_sessions import (
    MAX_CHUNK_ATTEMPTS,
    LocalSessions,
    SessionError,
    build_record,
)
from meetnotes.transcript import extract_meta, find_gaps, render

START = datetime(2026, 12, 7, 10, 0, tzinfo=UTC)
UUID = "3f1c2a9e-0000-4000-8000-000000000001"


@pytest.fixture
def sessions(tmp_path):
    s = LocalSessions(tmp_path / "state.db", tmp_path / "recordings", idle_minutes=30)
    yield s
    s.close()


def chunk(track, offset, *segments, language=None, duration=30.0):
    return {"track": track, "offset": offset, "duration": duration, "language": language,
            "segments": [{"start": a, "end": b, "text": t} for a, b, t in segments]}


def test_build_record_merges_tracks_in_time_order():
    chunks = [
        chunk("mic", 0, (1, 4, "Hola, ¿me oís?"), (20, 25, "Empezamos.")),
        chunk("system", 0, (5, 9, "Sí, perfecto."), (26, 29, "Vale.")),
        chunk("mic", 30, (2, 6, "Primer punto.")),
    ]
    rec = build_record(4, START, START + timedelta(minutes=1), chunks, {"mic": "Carlos"}, "es")
    assert [(s["start"], s["speaker"], s["text"]) for s in rec["segments"]] == [
        (1, "Carlos", "Hola, ¿me oís?"), (5, "Others", "Sí, perfecto."),
        (20, "Carlos", "Empezamos."), (26, "Others", "Vale."), (32, "Carlos", "Primer punto."),
    ]
    assert all(s["completed"] is True and s["language"] == "es" for s in rec["segments"])
    assert rec["start_time"] == "2026-12-07T10:00:00+00:00"
    assert rec["end_time"] == "2026-12-07T10:01:00+00:00"
    assert rec["id"] == 4 and rec["platform"] is None and "data" not in rec
    assert render(rec["segments"]).splitlines()[0] == "[00:00:01] Carlos: Hola, ¿me oís?"


def test_record_without_title_lets_claude_name_it():
    rec = build_record(1, START, None, [chunk("mic", 0, (1, 2, "hi"))], {})
    meta = extract_meta(rec, [])
    assert meta.has_calendar_title is False
    assert meta.title == "Meeting on 2026-12-07"
    assert meta.attendees == ["Me"] and meta.meeting_url is None
    assert rec["end_time"] == "2026-12-07T10:00:30+00:00"  # from the audio when not finished


def test_record_with_title_keeps_it():
    rec = build_record(1, START, None, [chunk("system", 0, (1, 2, "hi"))], {}, title="1:1 Ana")
    meta = extract_meta(rec, [])
    assert meta.title == "1:1 Ana" and meta.has_calendar_title is True
    assert meta.attendees == ["Others"]


def test_event_and_participants_are_kept_for_a_future_calendar_lookup(sessions):
    lid = sessions.create(UUID, START, event={"summary": "Planning", "attendees": ["a@x"]},
                          participants=[{"name": "Ana"}])
    sessions.finish(UUID, START + timedelta(minutes=5))
    record, participants = sessions.load(lid)
    meta = extract_meta(record, participants)
    assert meta.title == "Planning" and meta.has_calendar_title
    assert meta.attendees == ["Ana"]


def test_find_gaps_sees_missing_chunks():
    chunks = [chunk("mic", 0, (0, 29, "a")), chunk("mic", 600, (0, 29, "b"))]
    rec = build_record(1, START, None, chunks, {})
    assert find_gaps(rec["segments"], 630, 300) == [(29, 600)]


def test_create_is_idempotent_and_validates_ids(sessions):
    a = sessions.create(UUID, START, title="x")
    b = sessions.create(UUID, START + timedelta(hours=1), title="other")
    assert a == b
    assert sessions.create("another-session-id", START) != a
    with pytest.raises(SessionError):
        sessions.create("../../etc", START)


def test_chunks_are_idempotent_and_kept_on_disk(sessions, tmp_path):
    lid = sessions.create(UUID, START)
    assert sessions.add_chunk(UUID, "mic", 0, 0.0, wav(2)) == (lid, True)
    assert sessions.add_chunk(UUID, "mic", 0, 0.0, wav(5)) == (lid, False)  # resent: kept
    assert sessions.add_chunk(UUID, "system", 0, 0.0, wav(2)) == (lid, True)
    files = sorted(p.name for p in (tmp_path / "recordings" / UUID).iterdir())
    assert files == ["mic-00000.wav", "system-00000.wav"]
    pending = sessions.pending_chunks(datetime.now(UTC))
    assert [(c.track, c.idx, c.duration) for c in pending] == [("mic", 0, 2.0),
                                                                ("system", 0, 2.0)]
    assert sessions.summary(UUID)["chunks"] == {"pending": 2}


def test_bad_chunks_are_refused(sessions):
    sessions.create(UUID, START)
    with pytest.raises(SessionError):
        sessions.add_chunk(UUID, "camera", 0, 0, wav())
    with pytest.raises(SessionError):
        sessions.add_chunk(UUID, "mic", 0, 0, b"not audio")
    with pytest.raises(SessionError):
        sessions.add_chunk("unknown-session", "mic", 0, 0, wav())


def test_silent_chunks_are_not_transcribed(sessions):
    sessions.create(UUID, START)
    sessions.add_chunk(UUID, "mic", 0, 0, wav(), silent=True)
    assert sessions.pending_chunks(datetime.now(UTC)) == []
    sessions.finish(UUID, START)
    assert sessions.ready(START) == [1]


def test_ready_waits_for_finish_or_idle_and_for_transcripts(sessions):
    lid = sessions.create(UUID, START)
    sessions.add_chunk(UUID, "mic", 0, 0, wav())
    now = datetime.now(UTC)
    assert sessions.ready(now) == []
    sessions.finish(UUID, now)
    assert sessions.ready(now) == []  # still a chunk to transcribe
    c = sessions.pending_chunks(now)[0]
    sessions.save_transcript(c, [{"start": 0, "end": 1, "text": "hola"}], "es")
    assert sessions.ready(now) == [lid]
    record, _ = sessions.load(lid)
    assert record["segments"][0]["text"] == "hola"
    assert record["segments"][0]["language"] == "es"


def test_idle_session_counts_as_ended(sessions):
    lid = sessions.create(UUID, START)
    now = datetime.now(UTC)
    assert sessions.ready(now) == []
    assert sessions.ready(now + timedelta(minutes=31)) == [lid]


def test_failed_chunks_back_off_then_give_up(sessions):
    sessions.create(UUID, START)
    sessions.add_chunk(UUID, "mic", 0, 0, wav())
    now = datetime.now(UTC)
    c = sessions.pending_chunks(now)[0]
    assert sessions.chunk_failed(c, "429 rate limited", True, now) == "pending"
    assert sessions.pending_chunks(now) == []  # backing off
    later = now + timedelta(seconds=31)
    c = sessions.pending_chunks(later)[0]
    assert c.attempts == 1
    assert sessions.chunk_failed(c, "401 bad key", False, later) == "failed"
    assert sessions.summary(UUID)["chunks"] == {"failed": 1}


def test_retryable_failures_give_up_after_max_attempts(sessions):
    sessions.create(UUID, START)
    sessions.add_chunk(UUID, "mic", 0, 0, wav())
    now = datetime.now(UTC)
    statuses = []
    for _ in range(MAX_CHUNK_ATTEMPTS):
        now += timedelta(hours=1)
        statuses.append(sessions.chunk_failed(sessions.pending_chunks(now)[0], "503", True, now))
    assert statuses[-1] == "failed" and set(statuses[:-1]) == {"pending"}


def test_load_refuses_while_chunks_are_pending(sessions):
    lid = sessions.create(UUID, START)
    sessions.add_chunk(UUID, "mic", 0, 0, wav())
    with pytest.raises(RuntimeError, match="still being transcribed"):
        sessions.load(lid)
    with pytest.raises(SessionError):
        sessions.load(99)
