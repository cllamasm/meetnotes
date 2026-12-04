"""Turn Vexa transcript segments into readable text and meeting metadata."""

from __future__ import annotations

from collections import Counter
from dataclasses import dataclass, field
from datetime import UTC, datetime

from meetnotes.vexa import parse_time

UNKNOWN_SPEAKER = "Speaker"
TITLE_KEYS = ("summary", "SUMMARY", "title")


@dataclass
class MeetingMeta:
    meeting_id: int
    platform: str | None
    native_id: str | None
    title: str
    date: datetime
    duration_minutes: int
    language: str
    attendees: list[str] = field(default_factory=list)
    meeting_url: str | None = None
    has_calendar_title: bool = False


def _text(segment: dict) -> str:
    return " ".join(str(segment.get("text") or "").split())


def _speaker(segment: dict) -> str:
    return str(segment.get("speaker") or "").strip() or UNKNOWN_SPEAKER


def completed_segments(segments) -> list[dict]:
    """Segments Vexa marked as final (`completed: true`) that contain text."""
    return [
        s for s in (segments or [])
        if isinstance(s, dict) and s.get("completed") is True and _text(s)
    ]


def word_count(segments) -> int:
    return sum(len(_text(s).split()) for s in segments or [])


def _timestamp(seconds) -> str:
    try:
        total = max(0, int(float(seconds or 0)))
    except (TypeError, ValueError):
        total = 0
    return f"[{total // 3600:02d}:{total % 3600 // 60:02d}:{total % 60:02d}]"


def render(segments) -> str:
    """`[HH:MM:SS] Speaker: text` lines, merging consecutive turns of the same speaker."""
    turns: list[list] = []  # [start, speaker, [texts]]
    for s in segments or []:
        text = _text(s)
        if not text:
            continue
        speaker = _speaker(s)
        if turns and turns[-1][1] == speaker:
            turns[-1][2].append(text)
        else:
            turns.append([s.get("start"), speaker, [text]])
    return "\n".join(f"{_timestamp(start)} {spk}: {' '.join(txt)}" for start, spk, txt in turns)


def _calendar_title(record: dict) -> str | None:
    data = record.get("data")
    sources = data.get("calendar_sources") if isinstance(data, dict) else None
    if not isinstance(sources, list):
        return None
    for source in sources:
        event = source.get("event") if isinstance(source, dict) else None
        if not isinstance(event, dict):
            continue
        for key in TITLE_KEYS:
            value = event.get(key)
            if isinstance(value, str) and value.strip():
                return value.strip()
    return None


def _attendees(participants, segments) -> list[str]:
    names: list[str] = []
    seen: set[str] = set()

    def add(name):
        name = (name or "").strip()
        if name and name != UNKNOWN_SPEAKER and name.casefold() not in seen:
            seen.add(name.casefold())
            names.append(name)

    for p in participants or []:
        if not isinstance(p, dict):
            continue
        email = str(p.get("email") or "")
        add(p.get("name") or email.split("@", 1)[0])
    for s in segments:
        add(_speaker(s))
    return names


def extract_meta(record: dict, participants: list[dict]) -> MeetingMeta:
    segments = completed_segments(record.get("segments"))
    start = parse_time(record.get("start_time")) or datetime.now(UTC)
    end = parse_time(record.get("end_time"))
    duration = max(0, round((end - start).total_seconds() / 60)) if end else 0
    langs = Counter(s.get("language") for s in segments if s.get("language"))
    calendar_title = _calendar_title(record)
    return MeetingMeta(
        meeting_id=int(record.get("id") or 0),
        platform=record.get("platform"),
        native_id=record.get("native_meeting_id"),
        title=calendar_title or f"Meeting on {start:%Y-%m-%d}",
        date=start,
        duration_minutes=duration,
        language=langs.most_common(1)[0][0] if langs else "en",
        attendees=_attendees(participants, segments),
        meeting_url=record.get("constructed_meeting_url") or None,
        has_calendar_title=calendar_title is not None,
    )
