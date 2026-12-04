"""Sink interface: where finished notes are published."""

from __future__ import annotations

from typing import Protocol

from meetnotes.notes import ActionItem, MeetingNotes
from meetnotes.transcript import MeetingMeta


class SinkError(Exception):
    """Publishing the notes to a destination failed."""


class NotesSink(Protocol):
    name: str

    def publish(self, notes: MeetingNotes, transcript: str, meta: MeetingMeta) -> str:
        """Publish the notes and return a URL or file path."""
        ...


def action_item_text(item: ActionItem) -> str:
    """`task — owner — due`, leaving out the parts that are missing."""
    return " — ".join(part for part in (item.task, item.owner, item.due) if part)
