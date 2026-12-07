"""The poll loop: completed Vexa meetings and local recordings -> notes -> sinks."""

from __future__ import annotations

import logging
import threading
from collections.abc import Callable, Iterable
from datetime import UTC, datetime, timedelta
from typing import Protocol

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


def label(meeting_id: int, source: str = "vexa") -> str:
    """How a meeting is named to people: `7` for Vexa, `local:7` for a local recording."""
    return str(meeting_id) if source == "vexa" else f"{source}:{meeting_id}"


def parse_label(text: str) -> tuple[int, str]:
    """The inverse of `label`: `7` -> (7, "vexa"), `local:7` -> (7, "local")."""
    source, _, number = str(text).strip().rpartition(":")
    return int(number), source or "vexa"


class LocalRecordings(Protocol):
    """Where local recordings come from (meetnotes.local_sessions.LocalSessions)."""

    def ready(self, now: datetime) -> Iterable[int]:
        """Ids of recordings that ended and are fully transcribed."""

    def load(self, local_id: int) -> tuple[dict, list[dict]]:
        """(record in Vexa's transcript shape, participants) for one recording."""


class Worker:
    def __init__(self, settings: Settings, vexa: VexaClient | None, provider: NotesProvider,
                 sinks: list[NotesSink], store: Store,
                 now: Callable[[], datetime] = utcnow, backfill: bool = False,
                 local: LocalRecordings | None = None):
        self.settings = settings
        self.vexa = vexa
        self.provider = provider
        self.sinks = sinks
        self.store = store
        self.now = now
        self.backfill = backfill
        self.local = local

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

    def process_meeting(self, meeting_id: int, force: bool = False,
                        source: str = "vexa") -> str:
        """Process one meeting and return its final status."""
        row = self.store.get(meeting_id, source=source)
        if force:
            self.store.mark(meeting_id, "processing", outputs={}, notes_json=None, attempts=0,
                            source=source)
            row = self.store.get(meeting_id, source=source)
        elif not self._is_due(row):
            return row["status"]
        else:
            self.store.mark(meeting_id, "processing", source=source)
        outputs: dict = dict(row["outputs"]) if row else {}
        cached_notes = row.get("notes_json") if row else None
        try:
            if source == "local":
                if self.local is None:
                    raise RuntimeError("Local recordings are not enabled "
                                       "(set MEETNOTES_INGEST_TOKEN).")
                record, participants = self.local.load(meeting_id)
                return self.process_record(meeting_id, record, participants, outputs,
                                           cached_notes, source="local")
            if self.vexa is None:
                raise RuntimeError("The meeting bot is not enabled (MEETNOTES_MODE=record).")
            return self._process(meeting_id, outputs, cached_notes)
        except Exception as exc:  # noqa: BLE001 - every failure is recorded and retried
            return self._fail(meeting_id, str(exc), outputs, source=source)

    def _process(self, meeting_id: int, outputs: dict, cached_notes: str | None) -> str:
        """A Vexa meeting: fetch its transcript, wait for it to settle, then process it."""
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
                       outputs: dict, cached_notes: str | None, source: str = "vexa") -> str:
        """Notes for one transcript record (Vexa's shape) -> sinks. Returns the status.

        Shared by every source of transcripts: Vexa meetings and local recordings."""
        name = label(meeting_id, source)
        start = parse_time(record.get("start_time"))
        end = parse_time(record.get("end_time"))
        segments = relative_segments(completed_segments(record.get("segments")), start)
        words = word_count(segments)
        if words < self.settings.min_words:
            msg = f"Transcript has {words} words (minimum {self.settings.min_words})."
            if words == 0 and source == "local":
                msg += (" Nothing was heard, or transcription failed (check the microphone and "
                        "system audio devices with `meetnotes doctor --record`, and "
                        "MEETNOTES_TRANSCRIPTION_URL and its provider's usage limits).")
            elif words == 0:
                msg += (" The bot may not have been admitted, or transcription failed (check "
                        "the Vexa transcription service and its provider's usage limits).")
            log.info("Skipping meeting %s: %s", name, msg)
            self.store.mark(meeting_id, "skipped", error=msg, source=source)
            return "skipped"

        meta = extract_meta(record, participants)
        meta.source = source
        transcript = render(segments)
        duration = (end - start).total_seconds() if start and end else None
        warning = gap_warning(find_gaps(segments, duration, self.settings.gap_minutes * 60))
        if warning:
            log.warning("Meeting %s: %s", name, warning)
        self.store.mark(meeting_id, "processing", warning=warning, source=source)

        if cached_notes:
            notes = MeetingNotes.model_validate_json(cached_notes)
        else:
            log.info("Writing notes for meeting %s (%s words).", name, words)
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
            self.store.mark(meeting_id, "processing", notes_json=notes.model_dump_json(),
                            source=source)

        errors = []
        for sink in self.sinks:
            if sink.name in outputs:
                continue
            try:
                outputs[sink.name] = sink.publish(notes, transcript, meta)
                log.info("Meeting %s published to %s: %s", name, sink.name,
                         outputs[sink.name])
            except Exception as exc:  # noqa: BLE001 - one sink must not block the others
                errors.append(f"{sink.name}: {exc}")
        if errors:
            done = ", ".join(outputs) or "none"
            return self._fail(meeting_id, f"Sink failed ({'; '.join(errors)}). "
                                          f"Published: {done}.", outputs, source=source)
        self.store.mark(meeting_id, "done", outputs=outputs, source=source)
        return "done"

    def _fail(self, meeting_id: int, error: str, outputs: dict, source: str = "vexa") -> str:
        name = label(meeting_id, source)
        row = self.store.get(meeting_id, source=source)
        attempts = (row["attempts"] if row else 0) + 1
        nxt = None
        if attempts < MAX_ATTEMPTS:
            nxt = self.now() + timedelta(seconds=BACKOFF_BASE_SECONDS * 2 ** attempts)
            log.warning("Meeting %s failed (attempt %s/%s, retry at %s): %s", name,
                        attempts, MAX_ATTEMPTS, nxt.isoformat(), error)
        else:
            log.error("Meeting %s failed after %s attempts, giving up "
                      "(retry with `meetnotes process %s --force`): %s",
                      name, attempts, name, error)
        self.store.mark(meeting_id, "failed", error=error, outputs=outputs, attempts=attempts,
                        next_attempt_at=nxt, source=source)
        return "failed"

    # -- the loop --------------------------------------------------------------------

    def tick(self) -> None:
        if self.local is not None:
            try:
                self._tick_local()
            except Exception:  # noqa: BLE001 - Vexa meetings must still be processed
                log.exception("Unexpected error looking for local recordings")
        if self.vexa is not None:
            self._tick_vexa()

    def _tick_local(self) -> None:
        for local_id in self.local.ready(self.now()):
            if not self._is_due(self.store.get(local_id, source="local")):
                continue
            try:
                self.process_meeting(local_id, source="local")
            except Exception:  # noqa: BLE001
                log.exception("Unexpected error processing meeting %s", label(local_id, "local"))

    def _tick_vexa(self) -> None:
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
        sources = [name for name, on in (("Vexa meetings", self.vexa is not None),
                                         ("recordings", self.local is not None)) if on]
        log.info("meetnotes worker started: %s (poll every %ss).", " and ".join(sources),
                 self.settings.poll_interval)
        while not stop.is_set():
            try:
                self.tick()
            except Exception as exc:  # noqa: BLE001 - keep the loop alive
                log.error("Poll failed: %s", exc)
            stop.wait(self.settings.poll_interval)
