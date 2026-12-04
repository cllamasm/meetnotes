import json
from datetime import UTC, datetime
from pathlib import Path

from meetnotes.notes import ActionItem, LLMNotes, MeetingNotes
from meetnotes.transcript import (
    completed_segments,
    extract_meta,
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
