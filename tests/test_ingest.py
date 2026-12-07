from datetime import UTC, datetime, timedelta

import pytest
import requests
from audio import wav
from fakes import FakeTranscriber

from meetnotes.ingest import IngestServer, IngestService
from meetnotes.local_sessions import LocalSessions
from meetnotes.transcription import TranscriptionError

TOKEN = "t" * 64
UUID = "rec-0000-0000-0001"
AUTH = {"Authorization": f"Bearer {TOKEN}"}


class Clock:
    def __init__(self):
        self.now = datetime.now(UTC)

    def __call__(self):
        return self.now


@pytest.fixture
def service(tmp_path):
    sessions = LocalSessions(tmp_path / "state.db", tmp_path / "rec")
    svc = IngestService(sessions, TOKEN, FakeTranscriber(text="hola"), now=Clock())
    yield svc
    sessions.close()


@pytest.fixture
def server(service):
    srv = IngestServer(service, host="127.0.0.1", port=0).start()
    yield f"http://127.0.0.1:{srv.port}", service
    srv.stop()


def test_health_needs_no_token_but_everything_else_does(server):
    url, _ = server
    assert requests.get(f"{url}/health", timeout=5).json() == {"ok": True}
    assert requests.get(f"{url}/v1/ping", timeout=5).status_code == 401
    bad = {"Authorization": "Bearer nope"}
    r = requests.post(f"{url}/v1/sessions", json={"id": UUID}, headers=bad, timeout=5)
    assert r.status_code == 401 and "MEETNOTES_INGEST_TOKEN" in r.json()["error"]
    assert requests.get(f"{url}/v1/ping", headers=AUTH, timeout=5).status_code == 200


def test_session_chunks_and_finish_over_http(server):
    url, service = server
    r = requests.post(f"{url}/v1/sessions", headers=AUTH, timeout=5, json={
        "id": UUID, "started_at": "2026-12-07T10:00:00Z", "title": "Demo",
        "speakers": {"mic": "Carlos"}})
    assert r.status_code == 201
    local_id = r.json()["local_id"]
    again = requests.post(f"{url}/v1/sessions", json={"id": UUID}, headers=AUTH, timeout=5)
    assert again.json()["local_id"] == local_id

    chunk = f"{url}/v1/sessions/{UUID}/chunks/mic/0?offset=0"
    assert requests.put(chunk, data=wav(), headers=AUTH, timeout=5).status_code == 201
    r = requests.put(chunk, data=wav(), headers=AUTH, timeout=5)  # resent after a timeout
    assert r.status_code == 200 and r.json() == {"local_id": local_id, "new": False}
    requests.put(f"{url}/v1/sessions/{UUID}/chunks/system/0?offset=0&silent=1", data=wav(),
                 headers=AUTH, timeout=5)

    r = requests.post(f"{url}/v1/sessions/{UUID}/finish", json={}, headers=AUTH, timeout=5)
    assert r.status_code == 200 and r.json()["finished"] is True
    status = requests.get(f"{url}/v1/sessions/{UUID}", headers=AUTH, timeout=5).json()
    assert status["chunks"].get("silent") == 1


@pytest.mark.parametrize("method,path,kw,status", [
    ("put", "/v1/sessions/unknown-session/chunks/mic/0?offset=0", {"data": b""}, 404),
    ("put", f"/v1/sessions/{UUID}/chunks/camera/0?offset=0", {"data": b""}, 400),
    ("put", f"/v1/sessions/{UUID}/chunks/mic/0?offset=x", {"data": b""}, 400),
    ("put", f"/v1/sessions/{UUID}/chunks/mic/0?offset=0", {"data": b"not a wav"}, 400),
    ("post", "/v1/sessions", {"data": b"{not json"}, 400),
    ("post", "/v1/sessions", {"json": {"id": "../x"}}, 400),
    ("get", "/v1/nothing", {}, 404),
])
def test_bad_requests_get_clear_errors(server, method, path, kw, status):
    url, _ = server
    requests.post(f"{url}/v1/sessions", json={"id": UUID}, headers=AUTH, timeout=5)
    r = getattr(requests, method)(f"{url}{path}", headers=AUTH, timeout=5, **kw)
    assert r.status_code == status and r.json()["error"]


def test_chunks_are_transcribed_with_offsets(service):
    service.create_session({"id": UUID, "started_at": "2026-12-07T10:00:00Z",
                            "language": "es"})
    service.put_chunk(UUID, "mic", 0, {"offset": ["0"]}, wav())
    service.put_chunk(UUID, "system", 1, {"offset": ["30"]}, wav())
    assert service.wake.is_set()
    assert service.transcribe_pending() == 2
    assert [c["language"] for c in service.transcriber.calls] == ["es", "es"]
    assert service.transcribe_pending() == 0
    service.finish(UUID, {})
    lid = service.sessions.ready(service.now() + timedelta(seconds=1))[0]
    record, _ = service.sessions.load(lid)
    assert [(s["start"], s["speaker"]) for s in record["segments"]] == [(1.0, "Me"),
                                                                        (31.0, "Others")]


def test_transcription_errors_are_retried_then_given_up(service):
    service.transcriber.errors = [TranscriptionError("rate limited", 429),
                                  TranscriptionError("bad key", 401)]
    service.create_session({"id": UUID})
    service.put_chunk(UUID, "mic", 0, {"offset": ["0"]}, wav())
    service.transcribe_pending()
    assert service.sessions.summary(UUID)["chunks"] == {"pending": 1}
    assert service.transcribe_pending() == 0  # backing off
    service.now.now += timedelta(minutes=1)
    service.transcribe_pending()
    assert service.sessions.summary(UUID)["chunks"] == {"failed": 1}


def test_unexpected_transcriber_errors_are_retryable(service):
    service.transcriber.errors = [RuntimeError("boom")]
    service.create_session({"id": UUID})
    service.put_chunk(UUID, "mic", 0, {"offset": ["0"]}, wav())
    service.transcribe_pending()
    service.now.now += timedelta(minutes=1)
    service.transcribe_pending()
    assert service.sessions.summary(UUID)["chunks"] == {"done": 1}


def test_missing_audio_file_fails_the_chunk(service):
    service.create_session({"id": UUID})
    service.put_chunk(UUID, "mic", 0, {"offset": ["0"]}, wav())
    service.sessions.pending_chunks(service.now())[0].path.unlink()
    service.transcribe_pending()
    assert service.sessions.summary(UUID)["chunks"] == {"failed": 1}


def test_service_requires_a_token(tmp_path):
    with pytest.raises(ValueError):
        IngestService(LocalSessions(tmp_path / "s.db", tmp_path), "", FakeTranscriber())
