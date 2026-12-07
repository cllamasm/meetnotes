"""Meeting notes models: the contract between the provider and the sinks."""

from __future__ import annotations

from datetime import datetime

from pydantic import BaseModel, Field


class ActionItem(BaseModel):
    task: str = Field(description="What has to be done, as a short imperative sentence.")
    owner: str | None = Field(
        default=None,
        description="Person responsible, only if explicitly named in the meeting; else null.",
    )
    due: str | None = Field(
        default=None,
        description="Due date or deadline exactly as agreed in the meeting; else null.",
    )


class LLMNotes(BaseModel):
    """The part of the notes the language model writes."""

    summary: str = Field(description="3-6 sentence summary of the meeting.")
    key_points: list[str] = Field(default_factory=list, description="Main points discussed.")
    decisions: list[str] = Field(
        default_factory=list, description="Decisions explicitly agreed in the meeting."
    )
    action_items: list[ActionItem] = Field(default_factory=list)
    open_questions: list[str] = Field(
        default_factory=list, description="Questions raised and left unresolved."
    )
    title_suggestion: str | None = Field(
        default=None, description="A short descriptive meeting title (max 8 words)."
    )


class MeetingNotes(BaseModel):
    title: str
    date: datetime
    duration_minutes: int
    language: str
    attendees: list[str] = Field(default_factory=list)
    summary: str
    key_points: list[str] = Field(default_factory=list)
    decisions: list[str] = Field(default_factory=list)
    action_items: list[ActionItem] = Field(default_factory=list)
    open_questions: list[str] = Field(default_factory=list)
    meeting_url: str | None = None
    warnings: list[str] = Field(default_factory=list)
