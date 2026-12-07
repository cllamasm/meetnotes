"""The poll loop: completed Vexa meetings -> notes -> sinks."""

from __future__ import annotations

import logging
import threading
from collections.abc import Callable
from datetime import UTC, datetime, timedelta

from meetnotes.config import Settings
from meetnotes.notes import MeetingNotes
from meetnotes.providers.base import NotesProvider
from meetnotes.sinks.base import NotesSink
from meetnotes.store import Store
from meetnotes.transcript import (
    completed_segments,
    extract_meta,
    find_gaps,
    gap_warning,
    relative_segments,
    render,
    word_count,
)
from meetnotes.vexa import VexaClient, parse_time

log = logging.getLogger("meetnotes.worker")

MAX_ATTEMPTS = 3
SETTLE_SECONDS = 120
BACKOFF_BASE_SECONDS = 60


def utcnow() -> datetime:
    return datetime.now(UTC)


class Worker:
    def __init__(self, settings: Settings, vexa: VexaClient, provider: NotesProvider,
                 sinks: list[NotesSink], store: Store,
                 now: Callable[[], datetime] = utcnow, backfill: bool = False):
        self.settings = settings
        self.vexa = vexa
        self.provider = provider
        self.sinks = sinks
        self.store = store
        self.now = now
        self.backfill = backfill

    # -- one meeting -----------------------------------------------------------------

    def _is_due(self, row: dict | None) -> bool:
        """Whether a meeting with this store row should be (re)processed now."""
        if row is None:
            return True
        status = row["status"]
        if status in ("done", "skipped"):
            return False
        if status == "failed":
            if row["attempts"] >= MAX_ATTEMPTS:
                return False
            nxt = parse_time(row.get("next_attempt_at"))
            return nxt is None or nxt <= self.now()
        return True  # pending_settle, or processing left over from a crash

    def process_meeting(self, meeting_id: int, force: bool = False) -> str:
        """Process one meeting and return its final status."""
        row = self.store.get(meeting_id)
        if force:
            self.store.mark(meeting_id, "processing", outputs={}, notes_json=None, attempts=0)
            row = self.store.get(meeting_id)
        elif not self._is_due(row):
            return row["status"]
        else:
            self.store.mark(meeting_id, "processing")
        outputs: dict = dict(row["outputs"]) if row else {}
        cached_notes = row.get("notes_json") if row else None
        try:
            return self._process(meeting_id, outputs, cached_notes)
        except Exception as exc:  # noqa: BLE001 - every failure is recorded and retried
            return self._fail(meeting_id, str(exc), outputs)

    def _process(self, meeting_id: int, outputs: dict, cached_notes: str | None) -> str:
        record = self.vexa.get_transcript(meeting_id)
        end = parse_time(record.get("end_time"))
        if end is not None and (self.now() - end).total_seconds() < SETTLE_SECONDS:
            log.info("Meeting %s ended less than %ss ago; waiting.", meeting_id, SETTLE_SECONDS)
            self.store.mark(meeting_id, "pending_settle")
            return "pending_settle"
        participants: list[dict] = []
        if record.get("platform") and record.get("native_meeting_id"):
            participants = self.vexa.get_participants(record["platform"],
                                                      record["native_meeting_id"])
        return self.process_record(meeting_id, record, participants, outputs, cached_notes)

    def process_record(self, meeting_id: int, record: dict, participants: list[dict],
                       outputs: dict, cached_notes: str | None) -> str:
        """Notes for one transcript record (Vexa's shape) -> sinks. Returns the status.

        Shared by every source of transcripts: Vexa meetings and local recordings."""
        start = parse_time(record.get("start_time"))
        end = parse_time(record.get("end_time"))
        segments = relative_segments(completed_segments(record.get("segments")), start)
        words = word_count(segments)
        if words < self.settings.min_words:
            msg = f"Transcript has {words} words (minimum {self.settings.min_words})."
            if words == 0:
                msg += (" The bot may not have been admitted, or transcription failed (check "
                        "the Vexa transcription service and its provider's usage limits).")
            log.info("Skipping meeting %s: %s", meeting_id, msg)
            self.store.mark(meeting_id, "skipped", error=msg)
            return "skipped"

        meta = extract_meta(record, participants)
        transcript = render(segments)
        duration = (end - start).total_seconds() if start and end else None
        warning = gap_warning(find_gaps(segments, duration, self.settings.gap_minutes * 60))
        if warning:
            log.warning("Meeting %s: %s", meeting_id, warning)
        self.store.mark(meeting_id, "processing", warning=warning)

        if cached_notes:
            notes = MeetingNotes.model_validate_json(cached_notes)
        else:
            log.info("Writing notes for meeting %s (%s words).", meeting_id, words)
            llm = self.provider.generate(transcript, meta)
            title = meta.title
            if not meta.has_calendar_title and llm.title_suggestion:
                title = llm.title_suggestion.strip() or title
            notes = MeetingNotes(
                title=title, date=meta.date, duration_minutes=meta.duration_minutes,
                language=meta.language, attendees=meta.attendees, summary=llm.summary,
                key_points=llm.key_points, decisions=llm.decisions,
                action_items=llm.action_items, open_questions=llm.open_questions,
                meeting_url=meta.meeting_url, warnings=[warning] if warning else [],
            )
            self.store.mark(meeting_id, "processing", notes_json=notes.model_dump_json())

        errors = []
        for sink in self.sinks:
            if sink.name in outputs:
                continue
            try:
                outputs[sink.name] = sink.publish(notes, transcript, meta)
                log.info("Meeting %s published to %s: %s", meeting_id, sink.name,
                         outputs[sink.name])
            except Exception as exc:  # noqa: BLE001 - one sink must not block the others
                errors.append(f"{sink.name}: {exc}")
        if errors:
            done = ", ".join(outputs) or "none"
            return self._fail(meeting_id, f"Sink failed ({'; '.join(errors)}). "
                                          f"Published: {done}.", outputs)
        self.store.mark(meeting_id, "done", outputs=outputs)
        return "done"

    def _fail(self, meeting_id: int, error: str, outputs: dict) -> str:
        row = self.store.get(meeting_id)
        attempts = (row["attempts"] if row else 0) + 1
        nxt = None
        if attempts < MAX_ATTEMPTS:
            nxt = self.now() + timedelta(seconds=BACKOFF_BASE_SECONDS * 2 ** attempts)
            log.warning("Meeting %s failed (attempt %s/%s, retry at %s): %s", meeting_id,
                        attempts, MAX_ATTEMPTS, nxt.isoformat(), error)
        else:
            log.error("Meeting %s failed after %s attempts, giving up "
                      "(retry with `meetnotes process %s --force`): %s",
                      meeting_id, attempts, meeting_id, error)
        self.store.mark(meeting_id, "failed", error=error, outputs=outputs, attempts=attempts,
                        next_attempt_at=nxt)
        return "failed"

    # -- the loop --------------------------------------------------------------------

    def tick(self) -> None:
        now = self.now()
        installed_raw = self.store.get_meta("installed_at")
        if installed_raw is None:
            self.store.set_meta("installed_at", now.isoformat())
            installed = now
        else:
            installed = parse_time(installed_raw) or now
        since = now - timedelta(days=self.settings.lookback_days)
        for meeting in self.vexa.iter_completed_meetings(since):
            meeting_id = meeting.get("id")
            if meeting_id is None:
                continue
            end = parse_time(meeting.get("end_time"))
            if not self.backfill and end is not None and end < installed:
                continue
            if not self._is_due(self.store.get(meeting_id)):
                continue
            try:
                self.process_meeting(int(meeting_id))
            except Exception:  # noqa: BLE001
                log.exception("Unexpected error processing meeting %s", meeting_id)

    def run_forever(self, stop: threading.Event) -> None:
        log.info("meetnotes worker started (poll every %ss).", self.settings.poll_interval)
        while not stop.is_set():
            try:
                self.tick()
            except Exception as exc:  # noqa: BLE001 - keep the loop alive
                log.error("Poll failed: %s", exc)
            stop.wait(self.settings.poll_interval)
