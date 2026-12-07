import json
from datetime import UTC, datetime
from pathlib import Path

from meetnotes.notes import ActionItem, LLMNotes, MeetingNotes
from meetnotes.transcript import (
    completed_segments,
    extract_meta,
    find_gaps,
    gap_warning,
    relative_segments,
    render,
    word_count,
)

FIXTURES = Path(__file__).parent / "fixtures"


def load(name):
    return json.loads((FIXTURES / name).read_text(encoding="utf-8"))


def seg(speaker, text, start, completed=True, language="en"):
    return {"speaker": speaker, "text": text, "start": start, "completed": completed,
            "language": language}


def test_render_merges_same_speaker():
    out = render([seg("Ana", "Hello.", 1), seg("Ana", "Moving on.", 2), seg("Luis", "Okay.", 3),
                  seg("Ana", "Fin.", 4)])
    assert out.splitlines() == [
        "[00:00:01] Ana: Hello. Moving on.",
        "[00:00:03] Luis: Okay.",
        "[00:00:04] Ana: Fin.",
    ]


def test_render_timestamp_format():
    assert render([seg("X", "hi", 3723.9)]) == "[01:02:03] X: hi"


def test_render_unknown_speaker_and_blank_text():
    out = render([seg(None, "Can you hear me?", 0), seg("", "  ", 1), seg("  ", "Yes", 2)])
    assert out == "[00:00:00] Speaker: Can you hear me? Yes"


def test_only_completed_segments():
    data = load("transcript_es.json")
    done = completed_segments(data["segments"])
    assert len(done) == 6
    assert all(s["completed"] for s in done)
    assert completed_segments([{"text": "x", "completed": False}, {"text": "  "}]) == []
    assert word_count([seg("A", "one two  three", 0), seg("B", "four", 1)]) == 4


def test_title_from_calendar_snapshot():
    meta = extract_meta(load("transcript_es.json"), [])
    assert meta.title == "Revisión semanal de producción"
    assert meta.has_calendar_title is True
    for key in ("summary", "title"):
        rec = {"id": 1, "start_time": "2026-12-02T09:00:00Z",
               "data": {"calendar_sources": [{"event": {}}, {"event": {key: "Standup"}}]}}
        assert extract_meta(rec, []).title == "Standup"


def test_title_fallback_when_no_calendar_data():
    base = {"id": 1, "start_time": "2026-12-02T09:00:00Z", "end_time": "2026-12-02T09:30:00Z"}
    odd_shapes = [
        {},
        {"data": None},
        {"data": {}},
        {"data": {"calendar_sources": []}},
        {"data": {"calendar_sources": None}},
        {"data": {"calendar_sources": [{"event": {"DESCRIPTION": "no title"}}]}},
        {"data": {"calendar_sources": [{"event": "not a dict"}, "junk"]}},
        {"data": {"calendar_sources": {"event": {"summary": 5}}}},
    ]
    for extra in odd_shapes:
        meta = extract_meta({**base, **extra}, [])
        assert meta.title == "Meeting on 2026-12-02", extra
        assert meta.has_calendar_title is False


def test_attendees_dedup_invite_and_speaker():
    participants = [
        {"name": "Ana García", "email": "ana@x.com", "source": "invite"},
        {"name": None, "email": "boss@x.com", "source": "invite"},
        {"name": "luis pérez", "source": "speaker"},
    ]
    meta = extract_meta(load("transcript_es.json"), participants)
    assert meta.attendees == ["Ana García", "boss", "luis pérez", "Marta Ruiz"]


def test_language_majority():
    rec = {"id": 1, "start_time": "2026-12-02T09:00:00Z",
           "segments": [seg("A", "x", 0, language="es"), seg("A", "y", 1, language="en"),
                        seg("B", "z", 2, language="es"),
                        seg("B", "z", 3, completed=False, language="en"),
                        seg("B", "z", 4, completed=False, language="en")]}
    assert extract_meta(rec, []).language == "es"
    assert extract_meta({"id": 1, "start_time": "2026-12-02T09:00:00Z"}, []).language == "en"


def test_meta_basic_fields():
    meta = extract_meta(load("transcript_en.json"), [])
    assert meta.meeting_id == 202
    assert meta.platform == "teams"
    assert meta.native_id == "19:meeting_xyz"
    assert meta.date == datetime(2026, 12, 3, 15, 0, tzinfo=UTC)
    assert meta.duration_minutes == 45
    assert meta.meeting_url is None
    assert meta.title == "Meeting on 2026-12-03"


def test_notes_models_defaults():
    llm = LLMNotes(summary="s")
    assert llm.key_points == [] and llm.action_items == [] and llm.title_suggestion is None
    notes = MeetingNotes(title="t", date=datetime(2026, 1, 1, tzinfo=UTC), duration_minutes=3,
                         language="en", summary="s",
                         action_items=[ActionItem(task="do it")])
    assert notes.action_items[0].owner is None and notes.decisions == []


def timed(start, end, completed=True, text="words here"):
    return {"speaker": "Ana", "text": text, "start": start, "end": end, "completed": completed}


def test_no_gaps_when_speech_covers_the_meeting():
    segments = [timed(t, t + 50) for t in range(0, 1800, 60)]
    assert find_gaps(segments, 1800, 300) == []


def test_finds_gap_in_the_middle():
    segments = [timed(0, 10), timed(700, 710), timed(715, 720)]
    assert find_gaps(segments, 720, 300) == [(10, 700)]


def test_finds_gap_at_the_end():
    assert find_gaps([timed(0, 100)], 1800, 300) == [(100, 1800)]


def test_gap_at_the_start_needs_twice_the_threshold():
    # People arriving late is normal, so a quiet start is only flagged when it is long.
    assert find_gaps([timed(400, 1800)], 1800, 300) == []
    assert find_gaps([timed(700, 1800)], 1800, 300) == [(0, 700)]


def test_gaps_ignore_unfinished_and_empty_segments():
    segments = [timed(0, 10), timed(300, 900, completed=False), timed(400, 500, text=" "),
                timed(1000, 1010)]
    assert find_gaps(segments, 1010, 300) == [(10, 1000)]


def test_gap_uses_start_when_end_is_missing_and_handles_overlaps():
    segments = [{"text": "a", "start": 0, "completed": True}, timed(5, 600), timed(10, 20),
                timed(650, 700)]
    assert find_gaps(segments, 700, 300) == []


def test_unknown_duration_checks_only_gaps_between_speech():
    assert find_gaps([timed(0, 10)], None, 300) == []
    assert find_gaps([timed(0, 10), timed(900, 910)], 0, 300) == [(10, 900)]


def test_no_segments_means_no_gaps():
    assert find_gaps([], 1800, 300) == []


def test_gap_warning_text():
    assert gap_warning([]) is None
    text = gap_warning([(10, 700), (3600, 5400)])
    assert "00:00:10-00:11:40 (11 min)" in text
    assert "01:00:00-01:30:00 (30 min)" in text
    assert "transcription" in text.lower() and "incomplete" in text


MEETING_START = datetime(2026, 12, 6, 16, 19, 0, tzinfo=UTC)


def test_relative_segments_uses_absolute_times():
    # Vexa 0.12.29 sends start/end as Unix timestamps, plus absolute_*_time.
    s = {"text": "hola", "start": 1796573940.948, "end": 1796573972.436,
         "absolute_start_time": "2026-12-06T16:19:00.948000Z",
         "absolute_end_time": "2026-12-06T16:19:32.436000Z"}
    [out] = relative_segments([s], MEETING_START)
    assert round(out["start"], 3) == 0.948 and round(out["end"], 3) == 32.436
    assert s["start"] == 1796573940.948  # the input is not modified


def test_relative_segments_converts_unix_starts_without_absolute_times():
    epoch = MEETING_START.timestamp()
    [out] = relative_segments([{"text": "a", "start": epoch + 90, "end": epoch + 95}],
                              MEETING_START)
    assert (out["start"], out["end"]) == (90, 95)


def test_relative_segments_keeps_relative_times():
    segs = [{"text": "a", "start": 12.5, "end": 20}]
    assert relative_segments(segs, MEETING_START) == segs
    assert relative_segments(segs, None) == segs


def test_relative_segments_render_and_gaps_from_unix_times():
    epoch = MEETING_START.timestamp()
    segs = relative_segments([{"speaker": "Ana", "text": "hola", "start": epoch + 65,
                               "end": epoch + 70, "completed": True}], MEETING_START)
    assert render(segs) == "[00:01:05] Ana: hola"
    assert find_gaps(segs, 300, 600) == []
