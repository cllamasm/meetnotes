"""Publish notes as pages in a Notion database (REST API, no SDK)."""

from __future__ import annotations

import logging
from dataclasses import dataclass, field

from meetnotes.http import DEFAULT_TIMEOUT, error_detail, new_session
from meetnotes.notes import MeetingNotes
from meetnotes.sinks.base import SinkError, action_item_text
from meetnotes.transcript import MeetingMeta

log = logging.getLogger("meetnotes.notion")

NOTION_API = "https://api.notion.com/v1"
NOTION_VERSION = "2022-06-28"
TEXT_LIMIT = 2000  # characters per rich_text object
RICH_TEXT_LIMIT = 100  # rich_text objects per block
BLOCK_LIMIT = 100  # blocks per request
DATABASE_TITLE = "Meeting Notes"
DATABASE_PROPERTIES = {
    "Name": {"title": {}},
    "Date": {"date": {}},
    "Attendees": {"multi_select": {}},
    "Duration (min)": {"number": {}},
    "Meeting link": {"url": {}},
    "Vexa ID": {"number": {}},
}


# Columns meetnotes fills when the database has them: name -> accepted Notion types.
# The title column is found by type, whatever it is called.
COLUMN_TYPES = {
    "Date": ("date",),
    "Attendees": ("people", "multi_select", "rich_text"),
    "Duration (min)": ("number",),
    "Meeting link": ("url",),
    "Vexa ID": ("number",),
}


@dataclass
class Database:
    id: str
    title: str
    columns: dict[str, str] = field(default_factory=dict)  # column name -> Notion type

    @property
    def title_column(self) -> str | None:
        return next((n for n, t in self.columns.items() if t == "title"), None)

    def column(self, name: str) -> tuple[str, str] | None:
        """(actual name, type) of the column matching `name` (any case) with a usable type."""
        for actual, kind in self.columns.items():
            if actual.casefold() == name.casefold() and kind in COLUMN_TYPES[name]:
                return actual, kind
        return None

    def filled_columns(self) -> list[str]:
        names = [self.title_column] if self.title_column else []
        return names + [c[0] for c in map(self.column, COLUMN_TYPES) if c]


def _headers(token: str) -> dict:
    return {
        "Authorization": f"Bearer {token}",
        "Notion-Version": NOTION_VERSION,
        "Content-Type": "application/json",
    }


def _request(session, token: str, method: str, path: str, json=None) -> dict:
    try:
        resp = session.request(method, f"{NOTION_API}{path}", headers=_headers(token), json=json,
                               timeout=DEFAULT_TIMEOUT)
    except Exception as exc:
        raise SinkError(f"Cannot reach Notion: {exc}") from exc
    if not 200 <= resp.status_code < 300:
        raise SinkError(f"Notion {method} {path} failed ({resp.status_code}): "
                        f"{error_detail(resp)}")
    try:
        return resp.json()
    except ValueError:
        return {}


def _chunks(text: str, size: int) -> list[str]:
    return [text[i:i + size] for i in range(0, len(text), size)] or [""]


def _rich_texts(text: str, italic: bool = False) -> list[list[dict]]:
    """Rich text arrays for `text`, split so each block stays inside Notion's limits."""
    pieces = []
    for chunk in _chunks(text, TEXT_LIMIT):
        rt = {"type": "text", "text": {"content": chunk}}
        if italic:
            rt["annotations"] = {"italic": True}
        pieces.append(rt)
    return [pieces[i:i + RICH_TEXT_LIMIT] for i in range(0, len(pieces), RICH_TEXT_LIMIT)]


def _blocks(kind: str, text: str, **extra) -> list[dict]:
    return [{"object": "block", "type": kind, kind: {"rich_text": rt, **extra}}
            for rt in _rich_texts(text)]


def _heading(text: str, toggle: bool = False) -> dict:
    block = _blocks("heading_2", text)[0]
    if toggle:
        block["heading_2"]["is_toggleable"] = True
    return block


def _none() -> dict:
    rt = _rich_texts("None.", italic=True)[0]
    return {"object": "block", "type": "paragraph", "paragraph": {"rich_text": rt}}


def _list(items: list[str], kind: str = "bulleted_list_item", **extra) -> list[dict]:
    if not items:
        return [_none()]
    return [b for item in items for b in _blocks(kind, item, **extra)]


def _warning(text: str) -> list[dict]:
    return [{"object": "block", "type": "callout",
             "callout": {"rich_text": rt, "icon": {"type": "emoji", "emoji": "⚠️"},
                         "color": "yellow_background"}}
            for rt in _rich_texts(text)]


def body_blocks(notes: MeetingNotes, details: str | None = None) -> list[dict]:
    blocks = [b for w in notes.warnings for b in _warning(w)]
    if details:
        blocks += _blocks("paragraph", details)
    blocks.append(_heading("Summary"))
    blocks += _blocks("paragraph", notes.summary) if notes.summary.strip() else [_none()]
    blocks += [_heading("Key points"), *_list(notes.key_points)]
    blocks += [_heading("Decisions"), *_list(notes.decisions)]
    blocks += [_heading("Action items"),
               *_list([action_item_text(a) for a in notes.action_items], "to_do",
                      checked=False)]
    blocks += [_heading("Open questions"), *_list(notes.open_questions)]
    return blocks


def transcript_blocks(transcript: str) -> list[dict]:
    lines = [line for line in transcript.splitlines() if line.strip()]
    return [b for line in lines for b in _blocks("paragraph", line)]


def _batches(items: list, size: int = BLOCK_LIMIT) -> list[list]:
    return [items[i:i + size] for i in range(0, len(items), size)]


class NotionSink:
    name = "notion"

    def __init__(self, token: str, database_id: str, session=None):
        self._token = token
        self.database_id = database_id
        self.session = session or new_session()

    def _workspace_people(self) -> list[dict]:
        """Every person (not bot) in the workspace; empty if the integration may not list them."""
        people, cursor = [], None
        try:
            while True:
                path = "/users?page_size=100" + (f"&start_cursor={cursor}" if cursor else "")
                body = _request(self.session, self._token, "GET", path)
                people += [u for u in body.get("results") or [] if u.get("type") == "person"]
                cursor = body.get("next_cursor")
                if not (body.get("has_more") and cursor):
                    return people
        except SinkError as exc:
            log.warning("Cannot list Notion users, so attendees are not linked to people "
                        "(enable 'Read user information including email addresses' for the "
                        "integration): %s", exc)
            return []

    def _match_people(self, attendees: list[str]) -> tuple[list[str], list[str]]:
        """Notion user ids for the attendees, and the attendees with no matching user."""
        people = self._workspace_people() if attendees else []
        ids: list[str] = []
        unmatched: list[str] = []
        for attendee in attendees:
            key = attendee.strip().casefold()
            match = None
            for user in people:
                email = str((user.get("person") or {}).get("email") or "").casefold()
                names = {str(user.get("name") or "").strip().casefold(), email,
                         email.split("@", 1)[0] if email else ""}
                if key in names - {""}:
                    match = user["id"]
                    break
            if match is None:
                unmatched.append(attendee)
            elif match not in ids:
                ids.append(match)
        return ids, unmatched

    def _properties(self, db: Database, notes: MeetingNotes,
                    meta: MeetingMeta) -> tuple[dict, str | None]:
        """Values for the columns the database has, and a details line for the rest."""
        props: dict = {}
        details: list[str] = []
        if db.title_column:
            props[db.title_column] = {"title": _rich_texts(notes.title[:2000])[0]}

        date = db.column("Date")
        if date:
            props[date[0]] = {"date": {"start": notes.date.isoformat()}}
        else:
            details.append(f"Date: {notes.date:%Y-%m-%d %H:%M} UTC")

        duration = db.column("Duration (min)")
        if duration:
            props[duration[0]] = {"number": notes.duration_minutes}
        elif notes.duration_minutes:
            details.append(f"Duration: {notes.duration_minutes} min")

        attendees = db.column("Attendees")
        unlisted = notes.attendees
        if attendees and notes.attendees:
            name, kind = attendees
            if kind == "people":
                ids, missing = self._match_people(notes.attendees)
                if ids:
                    props[name] = {"people": [{"id": i} for i in ids]}
                unlisted = notes.attendees if missing else []
            elif kind == "multi_select":
                props[name] = {"multi_select": _options(notes.attendees)}
                unlisted = []
            else:
                props[name] = {"rich_text": _rich_texts(", ".join(notes.attendees))[0]}
                unlisted = []
        if unlisted:
            details.append(f"Attendees: {', '.join(unlisted)}")

        link = db.column("Meeting link")
        if link:
            props[link[0]] = {"url": notes.meeting_url or None}
        elif notes.meeting_url:
            details.append(f"Meeting link: {notes.meeting_url}")

        vexa = db.column("Vexa ID")
        if vexa and meta.source == "vexa":  # local recordings have no Vexa id
            props[vexa[0]] = {"number": meta.meeting_id}
        return props, " · ".join(details) or None

    def _append(self, block_id: str, children: list[dict]) -> list[dict]:
        body = _request(self.session, self._token, "PATCH", f"/blocks/{block_id}/children",
                        json={"children": children})
        return body.get("results") or []

    def publish(self, notes: MeetingNotes, transcript: str, meta: MeetingMeta) -> str:
        db = _get_database(self.session, self._token, self.database_id)
        properties, details = self._properties(db, notes, meta)
        body = body_blocks(notes, details)
        first, rest = body[:BLOCK_LIMIT], body[BLOCK_LIMIT:]
        page = _request(self.session, self._token, "POST", "/pages", json={
            "parent": {"database_id": self.database_id},
            "properties": properties,
            "children": first,
        })
        page_id = page.get("id")
        if not page_id:
            raise SinkError("Notion did not return a page id.")
        try:
            self._append_rest(page_id, rest, transcript)
        except SinkError:
            # Don't leave a half-written page behind: the retry creates a fresh one.
            self._archive(page_id)
            raise
        return page.get("url") or f"https://www.notion.so/{page_id.replace('-', '')}"

    def _append_rest(self, page_id: str, rest: list[dict], transcript: str) -> None:
        rest = [*rest, _heading("Transcript", toggle=True)]
        results: list[dict] = []
        for batch in _batches(rest):
            results = self._append(page_id, batch)
        toggle_id = results[-1].get("id") if results else None
        lines = transcript_blocks(transcript)
        if lines:
            if not toggle_id:
                raise SinkError("Notion did not return the transcript block id.")
            for batch in _batches(lines):
                self._append(toggle_id, batch)

    def _archive(self, page_id: str) -> None:
        try:
            _request(self.session, self._token, "PATCH", f"/pages/{page_id}",
                     json={"archived": True})
        except SinkError:
            pass  # best effort; the original error is what matters


def create_database(token: str, parent_page_id: str, session=None) -> str:
    """Create the "Meeting Notes" database under a page shared with the integration."""
    body = _request(session or new_session(), token, "POST", "/databases", json={
        "parent": {"type": "page_id", "page_id": parent_page_id},
        "title": [{"type": "text", "text": {"content": DATABASE_TITLE}}],
        "properties": DATABASE_PROPERTIES,
    })
    if not body.get("id"):
        raise SinkError("Notion did not return a database id.")
    return body["id"]


def _options(names: list[str]) -> list[dict]:
    """multi_select options: Notion forbids commas and caps names at 100 characters."""
    options, seen = [], set()
    for a in names:
        name = " ".join(a.replace(",", " ").split())[:100]
        if name and name.casefold() not in seen:
            seen.add(name.casefold())
            options.append({"name": name})
    return options


def _database(body: dict, database_id: str) -> Database:
    title = "".join(t.get("plain_text") or (t.get("text") or {}).get("content", "")
                    for t in body.get("title") or []) or "Untitled"
    columns = {name: spec.get("type") for name, spec in (body.get("properties") or {}).items()}
    return Database(id=body.get("id") or database_id, title=title, columns=columns)


def _get_database(session, token: str, database_id: str) -> Database:
    try:
        body = _request(session, token, "GET", f"/databases/{database_id}")
    except SinkError as exc:
        raise SinkError(f"{exc} If the database exists, share it with your integration "
                        "(open it in Notion > ••• > Connections).") from exc
    return _database(body, database_id)


def _child_databases(session, token: str, page_id: str) -> list[tuple[str, str]]:
    """(id, title) of the tables directly inside a page."""
    found, cursor = [], None
    while True:
        path = f"/blocks/{page_id}/children?page_size=100"
        body = _request(session, token, "GET", path + (f"&start_cursor={cursor}" if cursor else ""))
        found += [(b["id"], (b.get("child_database") or {}).get("title") or "Untitled")
                  for b in body.get("results") or [] if b.get("type") == "child_database"]
        cursor = body.get("next_cursor")
        if not (body.get("has_more") and cursor):
            return found


def resolve_database(token: str, database_or_page_id: str, session=None) -> Database:
    """The database with this id, or the only table inside the page with this id."""
    session = session or new_session()
    try:
        return _get_database(session, token, database_or_page_id)
    except SinkError as not_a_database:
        try:
            tables = _child_databases(session, token, database_or_page_id)
        except SinkError:
            raise not_a_database from None
        if not tables:
            raise not_a_database from None
        if len(tables) > 1:
            names = ", ".join(f'"{title}"' for _, title in tables)
            raise SinkError(f"That page has several tables ({names}); use the link of the one "
                            "you want.") from None
        return _get_database(session, token, tables[0][0])


def check_access(token: str, database_id: str, session=None) -> None:
    """Raise SinkError unless the integration can read the database."""
    _get_database(session or new_session(), token, database_id)
