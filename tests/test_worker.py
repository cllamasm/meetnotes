import threading
from datetime import UTC, datetime, timedelta

from meetnotes.config import Settings
from meetnotes.notes import LLMNotes
from meetnotes.providers.base import ProviderError
from meetnotes.sinks.base import SinkError
from meetnotes.store import Store
from meetnotes.vexa import VexaError
from meetnotes.worker import Worker

NOW = datetime(2026, 12, 4, 12, 0, tzinfo=UTC)
WORDS = " ".join(f"word{i}" for i in range(60))


def iso(dt):
    return dt.isoformat().replace("+00:00", "Z")


class FakeVexa:
    def __init__(self):
        self.meetings = {}
        self.transcript_calls = 0
        self.fail_transcript = False

    def add(self, mid, ended_ago=timedelta(minutes=10), text=WORDS, completed=True, title=None,
            segments=None):
        end = NOW - ended_ago
        rec = {"id": mid, "platform": "google_meet", "native_meeting_id": f"n-{mid}",
               "status": "completed", "start_time": iso(end - timedelta(minutes=30)),
               "end_time": iso(end), "constructed_meeting_url": "https://meet/x",
               "segments": segments or [{"speaker": "Ana", "text": text, "start": 1,
                                         "language": "en", "completed": completed}]}
        if title:
            rec["data"] = {"calendar_sources": [{"event": {"summary": title}}]}
        self.meetings[mid] = rec
        return rec

    def iter_completed_meetings(self, since):
        rows = sorted(self.meetings.values(), key=lambda r: r["end_time"], reverse=True)
        for r in rows:
            if datetime.fromisoformat(r["end_time"].replace("Z", "+00:00")) < since:
                return
            yield {k: v for k, v in r.items() if k != "segments"}

    def get_transcript(self, mid):
        self.transcript_calls += 1
        if self.fail_transcript:
            raise VexaError("Vexa down", 503)
        return self.meetings[mid]

    def get_participants(self, platform, native_id):
        return [{"name": "Luis", "source": "invite"}]


class FakeProvider:
    def __init__(self, error=None):
        self.calls = 0
        self.error = error

    def generate(self, transcript, meta):
        self.calls += 1
        if self.error:
            raise self.error
        return LLMNotes(summary=f"summary {self.calls}", title_suggestion="Suggested title")


class FakeSink:
    def __init__(self, name, fail=0):
        self.name = name
        self.fail = fail  # number of times to fail before succeeding
        self.published = []

    def publish(self, notes, transcript, meta):
        if self.fail:
            self.fail -= 1
            raise SinkError(f"{self.name} is down")
        self.published.append(notes)
        return f"{self.name}://{meta.meeting_id}"


class Clock:
    def __init__(self, now=NOW):
        self.now = now

    def __call__(self):
        return self.now


def make(tmp_path, vexa=None, provider=None, sinks=None, clock=None, backfill=True, **settings):
    clock = clock or Clock()
    store = Store(tmp_path / "state.db")
    w = Worker(Settings(**settings), vexa or FakeVexa(), provider or FakeProvider(),
               sinks if sinks is not None else [FakeSink("markdown")], store, now=clock,
               backfill=backfill)
    return w, store, clock


def test_processes_completed_meeting_end_to_end(tmp_path):
    vexa = FakeVexa()
    vexa.add(1, title="Weekly sync")
    sink = FakeSink("markdown")
    w, store, _ = make(tmp_path, vexa=vexa, sinks=[sink])
    w.tick()
    row = store.get(1)
    assert row["status"] == "done"
    assert row["outputs"] == {"markdown": "markdown://1"}
    notes = sink.published[0]
    assert notes.title == "Weekly sync"
    assert notes.attendees == ["Luis", "Ana"]
    assert notes.summary == "summary 1"
    assert notes.duration_minutes == 30 and notes.meeting_url == "https://meet/x"


def test_title_suggestion_used_without_calendar_title(tmp_path):
    vexa = FakeVexa()
    vexa.add(1)
    sink = FakeSink("markdown")
    w, _, _ = make(tmp_path, vexa=vexa, sinks=[sink])
    w.tick()
    assert sink.published[0].title == "Suggested title"


def test_idempotent_second_tick_does_nothing(tmp_path):
    vexa = FakeVexa()
    vexa.add(1)
    provider = FakeProvider()
    w, _, _ = make(tmp_path, vexa=vexa, provider=provider)
    w.tick()
    w.tick()
    assert provider.calls == 1
    assert vexa.transcript_calls == 1
    assert w.process_meeting(1) == "done" and provider.calls == 1


def test_skips_short_transcript(tmp_path):
    vexa = FakeVexa()
    vexa.add(1, text="hello there")
    vexa.add(2, text=WORDS, completed=False)  # only non-final segments
    provider = FakeProvider()
    w, store, _ = make(tmp_path, vexa=vexa, provider=provider)
    w.tick()
    assert provider.calls == 0
    assert store.get(1)["status"] == "skipped"
    assert "2 words" in store.get(1)["error"]
    assert store.get(2)["status"] == "skipped"
    w.tick()
    assert vexa.transcript_calls == 2  # skipped meetings are not fetched again


def test_empty_transcript_points_at_transcription(tmp_path):
    vexa = FakeVexa()
    vexa.add(1, text="")
    w, store, _ = make(tmp_path, vexa=vexa)
    w.tick()
    row = store.get(1)
    assert row["status"] == "skipped"
    assert "0 words" in row["error"] and "transcription" in row["error"].lower()


def full_segments(minutes=30):
    return [{"speaker": "Ana", "text": WORDS, "start": m * 60, "end": m * 60 + 55,
             "language": "en", "completed": True} for m in range(minutes)]


def test_transcript_gap_is_warned_in_store_and_notes(tmp_path):
    vexa = FakeVexa()
    vexa.add(1)  # one segment at second 1 of a 30-minute meeting
    sink = FakeSink("markdown")
    w, store, _ = make(tmp_path, vexa=vexa, sinks=[sink])
    w.tick()
    row = store.get(1)
    assert row["status"] == "done"
    assert "00:00:01-00:30:00" in row["warning"]
    assert sink.published[0].warnings == [row["warning"]]


def test_no_warning_when_transcript_covers_the_meeting(tmp_path):
    vexa = FakeVexa()
    vexa.add(1, segments=full_segments())
    sink = FakeSink("markdown")
    w, store, _ = make(tmp_path, vexa=vexa, sinks=[sink])
    w.tick()
    assert store.get(1)["warning"] is None
    assert sink.published[0].warnings == []


def test_unix_segment_times_give_no_false_gap(tmp_path):
    # Vexa 0.12.29 sends segment start/end as Unix timestamps.
    vexa = FakeVexa()
    rec = vexa.add(1)
    start = datetime.fromisoformat(rec["start_time"].replace("Z", "+00:00")).timestamp()
    rec["segments"] = [dict(s, start=start + s["start"], end=start + s["end"])
                       for s in full_segments()]
    sink = FakeSink("markdown")
    w, store, _ = make(tmp_path, vexa=vexa, sinks=[sink])
    w.tick()
    assert store.get(1)["status"] == "done"
    assert store.get(1)["warning"] is None


def test_gap_threshold_is_configurable(tmp_path):
    vexa = FakeVexa()
    vexa.add(1)
    w, store, _ = make(tmp_path, vexa=vexa, gap_minutes=60)
    w.tick()
    assert store.get(1)["warning"] is None


def test_warning_survives_a_failed_attempt(tmp_path):
    vexa = FakeVexa()
    vexa.add(1)
    w, store, _ = make(tmp_path, vexa=vexa, sinks=[FakeSink("notion", fail=1)])
    w.tick()
    row = store.get(1)
    assert row["status"] == "failed" and "00:30:00" in row["warning"]


def test_waits_for_settle(tmp_path):
    vexa = FakeVexa()
    vexa.add(1, ended_ago=timedelta(seconds=30))
    provider = FakeProvider()
    w, store, clock = make(tmp_path, vexa=vexa, provider=provider)
    w.tick()
    assert store.get(1)["status"] == "pending_settle"
    assert provider.calls == 0
    clock.now = NOW + timedelta(minutes=3)
    w.tick()
    assert store.get(1)["status"] == "done"


def test_partial_sink_failure_retries_only_failed_sink(tmp_path):
    vexa = FakeVexa()
    vexa.add(1)
    md, notion = FakeSink("markdown"), FakeSink("notion", fail=1)
    provider = FakeProvider()
    w, store, clock = make(tmp_path, vexa=vexa, provider=provider, sinks=[md, notion])
    w.tick()
    row = store.get(1)
    assert row["status"] == "failed"
    assert "notion is down" in row["error"]
    assert row["outputs"] == {"markdown": "markdown://1"}
    assert row["attempts"] == 1
    w.tick()  # backoff not elapsed yet
    assert len(notion.published) == 0
    clock.now = NOW + timedelta(minutes=5)
    w.tick()
    row = store.get(1)
    assert row["status"] == "done"
    assert row["outputs"] == {"markdown": "markdown://1", "notion": "notion://1"}
    assert len(md.published) == 1 and len(notion.published) == 1
    assert provider.calls == 1  # cached notes reused on retry
    assert notion.published[0].summary == "summary 1"


def test_gives_up_after_3_attempts(tmp_path):
    vexa = FakeVexa()
    vexa.add(1)
    provider = FakeProvider(error=ProviderError("bad json"))
    w, store, clock = make(tmp_path, vexa=vexa, provider=provider)
    for i in range(6):
        clock.now = NOW + timedelta(hours=i)
        w.tick()
    row = store.get(1)
    assert row["status"] == "failed" and row["attempts"] == 3
    assert provider.calls == 3
    assert row["next_attempt_at"] is None
    provider.error = None
    assert w.process_meeting(1, force=True) == "done"


def test_backoff_is_exponential(tmp_path):
    vexa = FakeVexa()
    vexa.add(1)
    w, store, _ = make(tmp_path, vexa=vexa, provider=FakeProvider(error=ProviderError("x")))
    w.tick()
    nxt = datetime.fromisoformat(store.get(1)["next_attempt_at"])
    assert nxt == NOW + timedelta(seconds=120)


def test_first_run_ignores_old_meetings_unless_backfill(tmp_path):
    vexa = FakeVexa()
    vexa.add(1, ended_ago=timedelta(hours=5))
    provider = FakeProvider()
    w, store, clock = make(tmp_path, vexa=vexa, provider=provider, backfill=False)
    w.tick()
    assert store.get(1) is None and provider.calls == 0
    assert store.get_meta("installed_at") == NOW.isoformat()
    # a meeting that ends after installation is processed
    clock.now = NOW + timedelta(hours=1)
    vexa.add(2, ended_ago=timedelta(minutes=-50))  # ended at NOW + 50 min
    w.tick()
    assert store.get(2)["status"] == "done" and store.get(1) is None
    # backfill processes the old one too
    w2 = Worker(w.settings, vexa, provider, w.sinks, store, now=clock, backfill=True)
    w2.tick()
    assert store.get(1)["status"] == "done"


def test_provider_error_marks_failed_with_message(tmp_path):
    vexa = FakeVexa()
    vexa.add(1)
    w, store, _ = make(tmp_path, vexa=vexa,
                       provider=FakeProvider(error=ProviderError("notes do not match schema")))
    assert w.process_meeting(1) == "failed"
    row = store.get(1)
    assert "notes do not match schema" in row["error"] and row["attempts"] == 1


def test_vexa_error_counts_as_attempt(tmp_path):
    vexa = FakeVexa()
    vexa.add(1)
    vexa.fail_transcript = True
    w, store, _ = make(tmp_path, vexa=vexa)
    assert w.process_meeting(1) == "failed"
    assert "Vexa down" in store.get(1)["error"]


def test_run_forever_survives_tick_errors(tmp_path):
    w, _, _ = make(tmp_path, poll_interval=0)
    stop = threading.Event()
    calls = []

    def bad_tick():
        calls.append(1)
        if len(calls) >= 3:
            stop.set()
        raise RuntimeError("boom")

    w.tick = bad_tick
    w.run_forever(stop)
    assert len(calls) == 3


def test_store_recent_and_meta(tmp_path):
    store = Store(tmp_path / "s.db")
    store.mark(1, "done", outputs={"markdown": "/x.md"})
    store.mark(2, "failed", error="boom", attempts_inc=True)
    rows = store.recent()
    assert [r["meeting_id"] for r in rows] == [2, 1]
    assert rows[0]["attempts"] == 1 and rows[1]["outputs"] == {"markdown": "/x.md"}
    store.set_meta("k", "v")
    assert store.get_meta("k") == "v" and store.get_meta("missing") is None


def test_store_adds_warning_column_to_old_databases(tmp_path):
    import sqlite3

    path = tmp_path / "old.db"
    db = sqlite3.connect(path)
    db.executescript(
        "CREATE TABLE meetings (meeting_id INTEGER PRIMARY KEY, status TEXT NOT NULL, "
        "attempts INTEGER NOT NULL DEFAULT 0, error TEXT, outputs_json TEXT NOT NULL "
        "DEFAULT '{}', notes_json TEXT, next_attempt_at TEXT, updated_at TEXT NOT NULL);"
        "INSERT INTO meetings (meeting_id, status, updated_at) VALUES (7, 'done', 'x');"
    )
    db.commit()
    db.close()
    store = Store(path)
    assert store.get(7)["warning"] is None
    store.mark(8, "done", warning="gap")
    store.mark(8, "done")
    assert store.get(8)["warning"] == "gap"  # kept unless given


def test_store_migrates_old_databases_to_sources(tmp_path):
    import sqlite3

    path = tmp_path / "old.db"
    db = sqlite3.connect(path)
    db.executescript(
        "CREATE TABLE meetings (meeting_id INTEGER PRIMARY KEY, status TEXT NOT NULL, "
        "attempts INTEGER NOT NULL DEFAULT 0, error TEXT, outputs_json TEXT NOT NULL "
        "DEFAULT '{}', notes_json TEXT, next_attempt_at TEXT, updated_at TEXT NOT NULL, "
        "warning TEXT);"
        "INSERT INTO meetings (meeting_id, status, attempts, outputs_json, updated_at, warning) "
        "VALUES (7, 'done', 2, '{\"markdown\": \"/n.md\"}', 'x', 'gap');"
        "CREATE TABLE meta (key TEXT PRIMARY KEY, value TEXT);"
        "INSERT INTO meta VALUES ('installed_at', 'y');"
    )
    db.commit()
    db.close()
    store = Store(path)
    row = store.get(7)
    assert row["source"] == "vexa" and row["status"] == "done" and row["attempts"] == 2
    assert row["outputs"] == {"markdown": "/n.md"} and row["warning"] == "gap"
    assert store.get_meta("installed_at") == "y"
    assert store.get(7, source="local") is None
    store.mark(7, "failed", error="x", source="local")  # the same id, another source
    assert store.get(7)["status"] == "done"
    assert store.get(7, source="local")["status"] == "failed"
    store.close()
    assert Store(path).get(7)["status"] == "done"  # reopening does not migrate again


def test_store_rejects_unknown_source(tmp_path):
    import pytest

    with pytest.raises(ValueError):
        Store(tmp_path / "s.db").mark(1, "done", source="zoom")


def test_labels_round_trip():
    from meetnotes.worker import label, parse_label

    assert label(7) == "7" and label(7, "local") == "local:7"
    assert parse_label("7") == (7, "vexa") and parse_label("local:7") == (7, "local")


def test_local_recording_goes_through_the_same_pipeline(tmp_path):
    from audio import wav

    from meetnotes.local_sessions import LocalSessions

    local = LocalSessions(tmp_path / "state.db", tmp_path / "rec")
    uuid = "local-session-0001"
    lid = local.create(uuid, NOW - timedelta(minutes=20), speakers={"mic": "Carlos"})
    local.add_chunk(uuid, "mic", 0, 0, wav())
    local.add_chunk(uuid, "system", 0, 0, wav())
    for c in local.pending_chunks(NOW):
        text = WORDS if c.track == "system" else "hola a todos"
        local.save_transcript(c, [{"start": 1 if c.track == "mic" else 3, "end": 9,
                                   "text": text}], "es")
    local.finish(uuid, NOW - timedelta(minutes=1))  # no settle wait for recordings
    vexa = FakeVexa()
    vexa.add(lid)  # a Vexa meeting with the same id must not clash
    sink = FakeSink("markdown")
    provider = FakeProvider()
    w, store, _ = make(tmp_path, vexa=vexa, provider=provider, sinks=[sink])
    w.local = local
    w.tick()
    assert store.get(lid, source="local")["status"] == "done"
    assert store.get(lid)["status"] == "done"  # the Vexa one, separately
    notes = next(n for n in sink.published if n.attendees == ["Carlos", "Others"])
    assert notes.title == "Suggested title"  # no --title: Claude's suggestion
    assert notes.language == "es" and notes.duration_minutes == 19
    assert provider.calls == 2
    w.tick()
    assert provider.calls == 2  # idempotent
    assert w.process_meeting(lid, force=True, source="local") == "done"
    assert provider.calls == 3


def test_local_recording_with_title_keeps_it(tmp_path):
    from audio import wav

    from meetnotes.local_sessions import LocalSessions

    local = LocalSessions(tmp_path / "state.db", tmp_path / "rec")
    local.create("local-session-0002", NOW - timedelta(minutes=5), title="1:1 with Ana")
    local.add_chunk("local-session-0002", "mic", 0, 0, wav())
    local.save_transcript(local.pending_chunks(NOW)[0],
                          [{"start": 0, "end": 5, "text": WORDS}], "en")
    local.finish("local-session-0002", NOW)
    sink = FakeSink("markdown")
    w, store, _ = make(tmp_path, sinks=[sink])
    w.local = local
    w.tick()
    assert sink.published[0].title == "1:1 with Ana"


def test_local_recording_without_speech_is_skipped_with_a_hint(tmp_path):
    from meetnotes.local_sessions import LocalSessions

    local = LocalSessions(tmp_path / "state.db", tmp_path / "rec")
    lid = local.create("local-session-0003", NOW)
    local.finish("local-session-0003", NOW)
    w, store, _ = make(tmp_path)
    w.local = local
    w.tick()
    row = store.get(lid, source="local")
    assert row["status"] == "skipped" and "doctor --record" in row["error"]


def test_local_errors_do_not_stop_vexa(tmp_path):
    class Broken:
        def ready(self, now):
            raise RuntimeError("disk full")

    vexa = FakeVexa()
    vexa.add(1)
    w, store, _ = make(tmp_path, vexa=vexa)
    w.local = Broken()
    w.tick()
    assert store.get(1)["status"] == "done"


def test_local_without_ingest_fails_clearly(tmp_path):
    w, store, _ = make(tmp_path)
    assert w.process_meeting(3, source="local") == "failed"
    assert "MEETNOTES_INGEST_TOKEN" in store.get(3, source="local")["error"]
