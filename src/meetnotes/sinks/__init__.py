"""Destinations for finished meeting notes."""

from __future__ import annotations

from meetnotes.config import Settings
from meetnotes.sinks.base import NotesSink, SinkError

__all__ = ["NotesSink", "SinkError", "get_sinks"]


def get_sinks(settings: Settings, session=None) -> list[NotesSink]:
    sinks: list[NotesSink] = []
    for name in settings.sinks:
        if name == "markdown":
            from meetnotes.sinks.markdown import MarkdownSink

            sinks.append(MarkdownSink(settings.markdown_dir))
        elif name == "notion":
            from meetnotes.sinks.notion import NotionSink

            if not (settings.notion_token and settings.notion_database_id):
                raise SinkError("NOTION_TOKEN and NOTION_DATABASE_ID are required for Notion.")
            sinks.append(NotionSink(settings.notion_token, settings.notion_database_id,
                                    session=session))
        else:
            raise SinkError(f"Unknown sink '{name}'.")
    return sinks
