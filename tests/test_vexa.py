from datetime import UTC, datetime

import pytest
from fakes import FakeResponse, FakeSession

from meetnotes.vexa import VexaClient, VexaError

BASE = "https://vexa.test"


def client(session):
    return VexaClient(BASE, "key-123", session=session)


def test_sends_api_key_header():
    s = FakeSession().route("GET", "/meetings", json={"meetings": []})
    client(s).ping()
    call = s.calls[0]
    assert call.headers["X-API-Key"] == "key-123"
    assert call.url == f"{BASE}/meetings"
    assert call.params == {"limit": 1}


def _m(mid, end):
    return {"id": mid, "status": "completed", "end_time": end}


def test_iter_completed_pages_and_stops_at_since():
    page1 = [_m(i, "2026-12-03T10:00:00Z") for i in range(50)]
    page2 = [_m(100, "2026-12-02T10:00:00Z"), _m(101, "2026-11-20T10:00:00Z"),
             _m(102, "2026-12-03T09:00:00Z")]
    s = FakeSession().route(
        "GET", "/meetings",
        responses=[FakeResponse(200, {"meetings": page1}), FakeResponse(200, {"meetings": page2}),
                   FakeResponse(200, {"meetings": []})],
    )
    since = datetime(2026, 12, 1, tzinfo=UTC)
    ids = [m["id"] for m in client(s).iter_completed_meetings(since)]
    assert ids == list(range(50)) + [100]
    assert len(s.calls) == 2
    assert s.calls[0].params == {"status": "completed", "limit": 50, "offset": 0}
    assert s.calls[1].params == {"status": "completed", "limit": 50, "offset": 50}


def test_iter_completed_stops_on_empty_page():
    s = FakeSession().route("GET", "/meetings", json={"meetings": []})
    since = datetime(2026, 12, 1, tzinfo=UTC)
    assert list(client(s).iter_completed_meetings(since)) == []
    assert len(s.calls) == 1


def test_iter_completed_accepts_plain_list_response():
    s = FakeSession().route(
        "GET", "/meetings",
        responses=[FakeResponse(200, [_m(1, "2026-12-03T10:00:00")]), FakeResponse(200, [])],
    )
    since = datetime(2026, 12, 1, tzinfo=UTC)
    assert [m["id"] for m in client(s).iter_completed_meetings(since)] == [1]


def test_get_transcript_by_id():
    s = FakeSession().route("GET", "/transcripts/by-id/42", json={"id": 42, "segments": []})
    assert client(s).get_transcript(42)["id"] == 42


def test_participants_404_returns_empty():
    s = FakeSession().route("GET", "/participants", status=404, json={"detail": "nope"})
    assert client(s).get_participants("google_meet", "abc-defg-hij") == []
    assert s.calls[0].url == f"{BASE}/meetings/google_meet/abc-defg-hij/participants"


def test_participants_returns_list():
    s = FakeSession().route("GET", "/participants",
                            json={"participants": [{"name": "Ana", "source": "invite"}]})
    assert client(s).get_participants("zoom", "1") == [{"name": "Ana", "source": "invite"}]


def test_add_calendar_posts_body():
    s = FakeSession().route("POST", "/user/calendars", json={"id": 7})
    out = client(s).add_calendar("Bot calendar", "https://cal/x.ics", "Notetaker (recording)")
    assert out == {"id": 7}
    assert s.calls[0].json == {
        "name": "Bot calendar",
        "ics_url": "https://cal/x.ics",
        "auto_join": True,
        "bot_name": "Notetaker (recording)",
    }


def test_calendar_sync_endpoints():
    # FakeSession checks the newest route first, so register the generic one first.
    s = (FakeSession()
         .route("GET", "/user/calendars", json={"calendars": [{"id": 7}]})
         .route("POST", "/user/calendars/7/sync", json={"status": "queued"})
         .route("GET", "/user/calendars/7/sync", json={"events_imported": 3}))
    c = client(s)
    assert c.list_calendars() == [{"id": 7}]
    assert c.sync_calendar(7) == {"status": "queued"}
    assert c.calendar_sync_status(7) == {"events_imported": 3}


def test_error_raises_vexa_error_with_status():
    s = FakeSession().route("GET", "/meetings", status=401, json={"detail": "Invalid API key"})
    with pytest.raises(VexaError) as exc:
        client(s).ping()
    assert exc.value.status == 401
    assert "Invalid API key" in str(exc.value)
    assert "key-123" not in str(exc.value)
