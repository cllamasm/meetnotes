"""Write notes as Markdown files with YAML front-matter."""

from __future__ import annotations

import json
import os
import re
import unicodedata
from pathlib import Path

from meetnotes.notes import MeetingNotes
from meetnotes.sinks.base import SinkError, action_item_text
from meetnotes.transcript import MeetingMeta

NONE = "_None._"


def slugify(text: str, max_len: int = 60) -> str:
    ascii_text = unicodedata.normalize("NFKD", text).encode("ascii", "ignore").decode()
    slug = re.sub(r"[^a-z0-9]+", "-", ascii_text.lower()).strip("-")
    return slug[:max_len].rstrip("-") or "meeting"


def _q(value) -> str:
    """A YAML-safe scalar (JSON strings are valid YAML)."""
    return json.dumps(value, ensure_ascii=False)


def _bullets(items: list[str]) -> str:
    return "\n".join(f"- {i}" for i in items) if items else NONE


def render_markdown(notes: MeetingNotes, transcript: str, meta: MeetingMeta) -> str:
    front = ["---", f"title: {_q(notes.title)}", f"date: {notes.date.isoformat()}"]
    if notes.attendees:
        front.append("attendees:")
        front += [f"  - {_q(a)}" for a in notes.attendees]
    else:
        front.append("attendees: []")
    front.append(f"meeting_url: {_q(notes.meeting_url)}")
    front.append(f"duration_minutes: {notes.duration_minutes}")
    front.append(f"{meta.source}_id: {meta.meeting_id}")  # vexa_id, or local_id
    front.append("---")
    actions = (
        "\n".join(f"- [ ] {action_item_text(a)}" for a in notes.action_items)
        if notes.action_items else NONE
    )
    body = [
        f"# {notes.title}",
        *(f"> ⚠️ {w}" for w in notes.warnings),
        f"## Summary\n\n{notes.summary.strip() or NONE}",
        f"## Key points\n\n{_bullets(notes.key_points)}",
        f"## Decisions\n\n{_bullets(notes.decisions)}",
        f"## Action items\n\n{actions}",
        f"## Open questions\n\n{_bullets(notes.open_questions)}",
        f"## Transcript\n\n{transcript.strip() or NONE}",
    ]
    return "\n".join(front) + "\n\n" + "\n\n".join(body) + "\n"


class MarkdownSink:
    name = "markdown"

    def __init__(self, directory: Path):
        self.directory = Path(directory)

    def publish(self, notes: MeetingNotes, transcript: str, meta: MeetingMeta) -> str:
        suffix = meta.meeting_id if meta.source == "vexa" else f"{meta.source}-{meta.meeting_id}"
        name = f"{notes.date:%Y-%m-%d}-{slugify(notes.title)}-{suffix}.md"
        path = self.directory / name
        tmp = path.with_suffix(".md.tmp")
        try:
            self.directory.mkdir(parents=True, exist_ok=True)
            tmp.write_text(render_markdown(notes, transcript, meta), encoding="utf-8")
            os.replace(tmp, path)
        except OSError as exc:
            raise SinkError(f"Cannot write {path}: {exc}") from exc
        return str(path)
