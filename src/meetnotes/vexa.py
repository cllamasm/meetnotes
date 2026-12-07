"""Thin client for the Vexa REST API (meetings, transcripts, participants, calendars)."""

from __future__ import annotations

from collections.abc import Iterator
from datetime import UTC, datetime
from typing import Any

from meetnotes.http import DEFAULT_TIMEOUT, error_detail, new_session

PAGE_SIZE = 50


class VexaError(Exception):
    """A Vexa API call failed. `status` is the HTTP status code (None for network errors)."""

    def __init__(self, message: str, status: int | None = None):
        super().__init__(message)
        self.status = status


def parse_time(value: Any) -> datetime | None:
    """Parse a Vexa ISO timestamp. Naive timestamps are treated as UTC."""
    if not value:
        return None
    if isinstance(value, datetime):
        dt = value
    else:
        try:
            dt = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
        except ValueError:
            return None
    return dt if dt.tzinfo else dt.replace(tzinfo=UTC)


class VexaClient:
    def __init__(self, base_url: str, api_key: str, session=None):
        self.base_url = base_url.rstrip("/")
        self._api_key = api_key
        self.session = session or new_session()

    def _request(self, method: str, path: str, *, params=None, json=None,
                 allow_404: bool = False):
        url = f"{self.base_url}{path}"
        try:
            resp = self.session.request(
                method, url, headers={"X-API-Key": self._api_key}, params=params, json=json,
                timeout=DEFAULT_TIMEOUT,
            )
        except Exception as exc:  # requests.RequestException and friends
            raise VexaError(f"Cannot reach Vexa at {self.base_url}: {exc}") from exc
        if allow_404 and resp.status_code == 404:
            return None
        if not 200 <= resp.status_code < 300:
            raise VexaError(
                f"Vexa {method} {path} failed ({resp.status_code}): {error_detail(resp)}",
                resp.status_code,
            )
        try:
            return resp.json()
        except ValueError:
            return {}

    def ping(self) -> None:
        """Check the URL and API key work."""
        self._request("GET", "/meetings", params={"limit": 1})

    def iter_completed_meetings(self, since: datetime) -> Iterator[dict]:
        """Yield completed meetings (newest first) whose end_time is >= since."""
        offset = 0
        while True:
            body = self._request(
                "GET", "/meetings",
                params={"status": "completed", "limit": PAGE_SIZE, "offset": offset},
            )
            rows = body.get("meetings", []) if isinstance(body, dict) else (body or [])
            if not rows:
                return
            for row in rows:
                end = parse_time(row.get("end_time"))
                if end is not None and end < since:
                    return
                yield row
            if len(rows) < PAGE_SIZE:
                return
            offset += len(rows)

    def get_transcript(self, meeting_id: int) -> dict:
        return self._request("GET", f"/transcripts/by-id/{meeting_id}")

    def get_participants(self, platform: str, native_id: str) -> list[dict]:
        body = self._request(
            "GET", f"/meetings/{platform}/{native_id}/participants", allow_404=True
        )
        if not body:
            return []
        if isinstance(body, list):
            return body
        return body.get("participants") or []

    def list_calendars(self) -> list[dict]:
        body = self._request("GET", "/user/calendars")
        if isinstance(body, list):
            return body
        return body.get("calendars") or []

    def add_calendar(self, name: str, ics_url: str, bot_name: str, auto_join: bool = True) -> dict:
        return self._request(
            "POST", "/user/calendars",
            json={"name": name, "ics_url": ics_url, "auto_join": auto_join, "bot_name": bot_name},
        )

    def update_calendar(self, calendar_id, **fields) -> dict:
        return self._request("PATCH", f"/user/calendars/{calendar_id}", json=fields)

    def sync_calendar(self, calendar_id) -> dict:
        return self._request("POST", f"/user/calendars/{calendar_id}/sync")

    def calendar_sync_status(self, calendar_id) -> dict:
        return self._request("GET", f"/user/calendars/{calendar_id}/sync")
