"""Provider interface, shared prompt building and JSON helpers."""

from __future__ import annotations

import json
from importlib import resources
from pathlib import Path
from typing import Protocol

from pydantic import ValidationError

from meetnotes.notes import LLMNotes
from meetnotes.transcript import MeetingMeta


class ProviderError(Exception):
    """The language model could not produce valid notes."""


class NotesProvider(Protocol):
    def generate(self, transcript: str, meta: MeetingMeta) -> LLMNotes: ...


def load_system_prompt(path: Path | None) -> str:
    if path:
        return Path(path).read_text(encoding="utf-8")
    return resources.files("meetnotes").joinpath("prompts/notes.md").read_text(encoding="utf-8")


def language_instruction(meta: MeetingMeta, notes_language: str) -> str:
    if not notes_language or notes_language.lower() == "auto":
        return (
            "Write the notes in the language of the meeting "
            f"(detected from the transcript: {meta.language})."
        )
    return f"Write the notes in {notes_language}."


def _header(meta: MeetingMeta, notes_language: str) -> str:
    attendees = ", ".join(meta.attendees) or "unknown"
    return (
        f"Meeting: {meta.title}\n"
        f"Date: {meta.date:%Y-%m-%d %H:%M} UTC\n"
        f"Duration: {meta.duration_minutes} minutes\n"
        f"Attendees: {attendees}\n\n"
        f"{language_instruction(meta, notes_language)}\n"
    )


def build_user_prompt(transcript: str, meta: MeetingMeta, notes_language: str,
                      part: tuple[int, int] | None = None) -> str:
    scope = ""
    if part:
        scope = (
            f"\nThis is part {part[0]} of {part[1]} of a long transcript. Write notes for "
            "this part only; they will be merged with the notes of the other parts.\n"
        )
    return (
        f"{_header(meta, notes_language)}{scope}\n"
        f"<transcript>\n{transcript}\n</transcript>\n\n"
        "Write the meeting notes for this transcript."
    )


def build_merge_prompt(partials: list[LLMNotes], meta: MeetingMeta, notes_language: str) -> str:
    blocks = "\n\n".join(
        f"<part n=\"{i}\">\n{p.model_dump_json(indent=1)}\n</part>"
        for i, p in enumerate(partials, 1)
    )
    return (
        f"{_header(meta, notes_language)}\n"
        "The transcript was too long for one request, so notes were written for each part "
        "separately. Merge them into the notes for the whole meeting: one summary, no "
        "duplicate bullets, and keep every action item, decision and open question that "
        "is still relevant. Do not add anything that is not in the partial notes.\n\n"
        f"{blocks}"
    )


def parse_notes(text: str) -> LLMNotes:
    """Validate a JSON object (possibly surrounded by other text) as LLMNotes."""
    obj = extract_json_object(text)
    if obj is None:
        raise ProviderError("The model response did not contain a JSON object.")
    try:
        return LLMNotes.model_validate(obj)
    except ValidationError as exc:
        raise ProviderError(f"The model's notes do not match the schema: {exc}") from exc


def extract_json_object(text: str) -> dict | None:
    """Return the first decodable top-level JSON object in `text`."""
    decoder = json.JSONDecoder()
    start = text.find("{")
    while start != -1:
        try:
            obj, _ = decoder.raw_decode(text, start)
        except ValueError:
            start = text.find("{", start + 1)
            continue
        if isinstance(obj, dict):
            return obj
        start = text.find("{", start + 1)
    return None
