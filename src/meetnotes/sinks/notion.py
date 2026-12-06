"""Publish notes as pages in a Notion database (REST API, no SDK)."""

from __future__ import annotations

from meetnotes.http import DEFAULT_TIMEOUT, error_detail, new_session
from meetnotes.notes import MeetingNotes
from meetnotes.sinks.base import SinkError, action_item_text
from meetnotes.transcript import MeetingMeta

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


def body_blocks(notes: MeetingNotes) -> list[dict]:
    blocks = [b for w in notes.warnings for b in _warning(w)]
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

    def _properties(self, notes: MeetingNotes, meta: MeetingMeta) -> dict:
        attendees, seen = [], set()
        for a in notes.attendees:
            name = " ".join(a.replace(",", " ").split())[:100]
            if name and name.casefold() not in seen:
                seen.add(name.casefold())
                attendees.append({"name": name})
        return {
            "Name": {"title": _rich_texts(notes.title[:2000])[0]},
            "Date": {"date": {"start": notes.date.isoformat()}},
            "Attendees": {"multi_select": attendees},
            "Duration (min)": {"number": notes.duration_minutes},
            "Meeting link": {"url": notes.meeting_url or None},
            "Vexa ID": {"number": meta.meeting_id},
        }

    def _append(self, block_id: str, children: list[dict]) -> list[dict]:
        body = _request(self.session, self._token, "PATCH", f"/blocks/{block_id}/children",
                        json={"children": children})
        return body.get("results") or []

    def publish(self, notes: MeetingNotes, transcript: str, meta: MeetingMeta) -> str:
        body = body_blocks(notes)
        first, rest = body[:BLOCK_LIMIT], body[BLOCK_LIMIT:]
        page = _request(self.session, self._token, "POST", "/pages", json={
            "parent": {"database_id": self.database_id},
            "properties": self._properties(notes, meta),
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


def check_access(token: str, database_id: str, session=None) -> None:
    """Raise SinkError unless the integration can read the database."""
    _request(session or new_session(), token, "GET", f"/databases/{database_id}")
