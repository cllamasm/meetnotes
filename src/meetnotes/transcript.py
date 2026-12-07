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
    source: str = "vexa"  # "vexa" or "local" (a `meetnotes record` recording)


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


def _seconds(value) -> float | None:
    try:
        return float(value)
    except (TypeError, ValueError):
        return None


# A start this large is a Unix timestamp, not seconds into a meeting (about 3 years).
_UNIX_TIME_FLOOR = 100_000_000


def relative_segments(segments, meeting_start: datetime | None) -> list[dict]:
    """Copies of the segments with `start`/`end` in seconds from the meeting start.

    Older Vexa sends them that way already; Vexa 0.12.29 sends Unix timestamps (plus
    `absolute_start_time`/`absolute_end_time`), which would put every timestamp decades in."""
    if meeting_start is None:
        return list(segments or [])
    origin = meeting_start.timestamp()
    out = []
    for s in segments or []:
        s = dict(s)
        for key in ("start", "end"):
            absolute = parse_time(s.get(f"absolute_{key}_time"))
            value = _seconds(s.get(key))
            if absolute is not None:
                s[key] = max(0.0, (absolute - meeting_start).total_seconds())
            elif value is not None and value >= _UNIX_TIME_FLOOR:
                s[key] = max(0.0, value - origin)
        out.append(s)
    return out


def find_gaps(segments, duration_seconds: float | None,
              min_gap_seconds: float) -> list[tuple[float, float]]:
    """Stretches of at least `min_gap_seconds` with no transcribed speech.

    A long silence usually means transcription stopped (a failing or rate-limited
    transcription service, or the bot dropped), not that nobody spoke. A quiet start is only
    reported at twice the threshold, since people often join late. The end of the meeting
    is checked only when its duration is known.
    """
    spans = []
    for s in completed_segments(segments):
        start = _seconds(s.get("start"))
        if start is None:
            continue
        end = _seconds(s.get("end"))
        spans.append((start, max(start, end if end is not None else start)))
    if not spans:
        return []
    spans.sort()
    gaps: list[tuple[float, float]] = []
    if spans[0][0] >= 2 * min_gap_seconds:
        gaps.append((0, spans[0][0]))
    covered = spans[0][1]
    for start, end in spans[1:]:
        if start - covered >= min_gap_seconds:
            gaps.append((covered, start))
        covered = max(covered, end)
    if duration_seconds and duration_seconds - covered >= min_gap_seconds:
        gaps.append((covered, duration_seconds))
    return gaps


def gap_warning(gaps: list[tuple[float, float]]) -> str | None:
    """A human-readable warning for transcript gaps, or None when there are none."""
    if not gaps:
        return None
    spans = ", ".join(
        f"{_timestamp(a)[1:-1]}-{_timestamp(b)[1:-1]} ({int((b - a) // 60)} min)"
        for a, b in gaps
    )
    return (
        f"Transcript has gaps with no speech: {spans}. Transcription may have failed (check "
        "the Vexa transcription service and its provider's usage limits); these notes may "
        "be incomplete."
    )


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
