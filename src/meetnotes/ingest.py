"""The ingest endpoint: receives `meetnotes record` audio and transcribes it as it arrives.

It runs inside `meetnotes run` (the Docker container) when MEETNOTES_INGEST_TOKEN is set.
Docker publishes it only on 127.0.0.1 of the host, and every call but /health needs the token.

    GET  /health                                       no token; {"ok": true}
    GET  /v1/ping                                      checks the token
    POST /v1/sessions                                  {"id": uuid, "started_at": iso,
                                                        "title"?, "language"?, "speakers"?,
                                                        "event"?, "participants"?}
    PUT  /v1/sessions/{uuid}/chunks/{track}/{index}?offset=SECONDS[&silent=1]
                                                       body: a WAV file (16 kHz mono)
    POST /v1/sessions/{uuid}/finish                    {"ended_at"?: iso}
    GET  /v1/sessions/{uuid}                           chunk counts and the local id

Every call is idempotent: a session is identified by the uuid the recorder chose, and a
chunk by (session, track, index), so the recorder can resend anything after an error.
"""

from __future__ import annotations

import hmac
import json
import logging
import re
import threading
from collections.abc import Callable
from datetime import UTC, datetime
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, urlsplit

from meetnotes.local_sessions import Chunk, LocalSessions, SessionError
from meetnotes.transcription import TranscriptionError
from meetnotes.vexa import parse_time

log = logging.getLogger("meetnotes.ingest")

MAX_BODY = 50 * 1024 * 1024
TRANSCRIBE_IDLE_SECONDS = 5
_CHUNK = re.compile(r"^/v1/sessions/([^/]+)/chunks/([^/]+)/(\d+)$")
_FINISH = re.compile(r"^/v1/sessions/([^/]+)/finish$")
_SESSION = re.compile(r"^/v1/sessions/([^/]+)$")


def utcnow() -> datetime:
    return datetime.now(UTC)


class _HTTPError(Exception):
    def __init__(self, status: int, message: str):
        super().__init__(message)
        self.status = status


class IngestService:
    """The endpoint's logic, without HTTP: what each call does, and the transcription."""

    def __init__(self, sessions: LocalSessions, token: str, transcriber,
                 now: Callable[[], datetime] = utcnow):
        if not token:
            raise ValueError("the ingest endpoint needs a token")
        self.sessions = sessions
        self._token = token
        self.transcriber = transcriber
        self.now = now
        self.wake = threading.Event()

    def authorized(self, header: str | None) -> bool:
        scheme, _, value = (header or "").partition(" ")
        return scheme.lower() == "bearer" and hmac.compare_digest(value.strip(), self._token)

    # -- calls -----------------------------------------------------------------------

    def create_session(self, body: dict) -> tuple[int, dict]:
        started = parse_time(body.get("started_at")) or self.now()
        local_id = self.sessions.create(
            str(body.get("id") or ""), started, title=body.get("title"),
            language=body.get("language"), speakers=body.get("speakers"),
            event=body.get("event") if isinstance(body.get("event"), dict) else None,
            participants=body.get("participants")
            if isinstance(body.get("participants"), list) else None,
        )
        log.info("Recording local:%s started (%s).", local_id, body.get("title") or "no title")
        return 201, {"local_id": local_id}

    def put_chunk(self, uuid: str, track: str, idx: int, query: dict,
                  audio: bytes) -> tuple[int, dict]:
        try:
            offset = float(query.get("offset", ["0"])[0])
        except ValueError as exc:
            raise SessionError("offset must be a number of seconds") from exc
        silent = query.get("silent", ["0"])[0] in ("1", "true")
        local_id, new = self.sessions.add_chunk(uuid, track, idx, offset, audio, silent=silent)
        if new and not silent:
            self.wake.set()
        return (201 if new else 200), {"local_id": local_id, "new": new}

    def finish(self, uuid: str, body: dict) -> tuple[int, dict]:
        ended = parse_time(body.get("ended_at")) or self.now()
        local_id = self.sessions.finish(uuid, ended)
        log.info("Recording local:%s finished; notes follow once it is transcribed.", local_id)
        return 200, self.sessions.summary(uuid)

    # -- transcription ---------------------------------------------------------------

    def transcribe_pending(self) -> int:
        """Transcribe every chunk that is due. Returns how many were attempted."""
        chunks = self.sessions.pending_chunks(self.now())
        for chunk in chunks:
            self._transcribe(chunk)
        return len(chunks)

    def _transcribe(self, chunk: Chunk) -> None:
        name = f"local:{chunk.session_id} {chunk.track} #{chunk.idx}"
        try:
            audio = chunk.path.read_bytes()
        except OSError as exc:
            self.sessions.chunk_failed(chunk, f"audio file missing: {exc}", False, self.now())
            log.error("Chunk %s: audio file missing (%s).", name, exc)
            return
        try:
            result = self.transcriber.transcribe(audio, chunk.path.name, chunk.language)
        except Exception as exc:  # noqa: BLE001 - recorded on the chunk and retried
            retryable = exc.retryable if isinstance(exc, TranscriptionError) else True
            status = self.sessions.chunk_failed(chunk, str(exc), retryable, self.now())
            level = logging.ERROR if status == "failed" else logging.WARNING
            log.log(level, "Chunk %s: %s (%s).", name, exc,
                    "giving up; the notes will show a gap" if status == "failed"
                    else "will retry")
            return
        self.sessions.save_transcript(chunk, result.segments, result.language)

    def run_transcriber(self, stop: threading.Event) -> None:
        while not stop.is_set():
            try:
                busy = self.transcribe_pending()
            except Exception:  # noqa: BLE001 - keep transcribing
                log.exception("Transcription loop error")
                busy = 0
            if not busy:
                self.wake.wait(TRANSCRIBE_IDLE_SECONDS)
                self.wake.clear()


def _handler(service: IngestService):
    class Handler(BaseHTTPRequestHandler):
        server_version = "meetnotes-ingest"
        protocol_version = "HTTP/1.1"

        def log_message(self, fmt, *args):  # quiet: the service logs what matters
            log.debug("%s " + fmt, self.address_string(), *args)

        def _send(self, status: int, body: dict) -> None:
            data = json.dumps(body).encode()
            self.send_response(status)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)

        def _body(self) -> bytes:
            try:
                length = int(self.headers.get("Content-Length") or 0)
            except ValueError as exc:
                raise _HTTPError(400, "bad Content-Length") from exc
            if length > MAX_BODY:
                raise _HTTPError(413, f"body larger than {MAX_BODY} bytes")
            return self.rfile.read(length) if length else b""

        def _json(self) -> dict:
            raw = self._body()
            try:
                body = json.loads(raw or b"{}")
            except ValueError as exc:
                raise _HTTPError(400, "body is not JSON") from exc
            if not isinstance(body, dict):
                raise _HTTPError(400, "body must be a JSON object")
            return body

        def _route(self, method: str) -> tuple[int, dict]:
            url = urlsplit(self.path)
            path = url.path.rstrip("/") or "/"
            if method == "GET" and path == "/health":
                return 200, {"ok": True}
            if not service.authorized(self.headers.get("Authorization")):
                self._body()  # drain, so the connection stays usable
                raise _HTTPError(401, "missing or wrong token (MEETNOTES_INGEST_TOKEN)")
            if method == "GET" and path == "/v1/ping":
                return 200, {"ok": True}
            if method == "POST" and path == "/v1/sessions":
                return service.create_session(self._json())
            m = _CHUNK.match(path)
            if method == "PUT" and m:
                return service.put_chunk(m[1], m[2], int(m[3]), parse_qs(url.query),
                                         self._body())
            m = _FINISH.match(path)
            if method == "POST" and m:
                return service.finish(m[1], self._json())
            m = _SESSION.match(path)
            if method == "GET" and m:
                return 200, service.sessions.summary(m[1])
            raise _HTTPError(404, f"no such endpoint: {method} {path}")

        def _handle(self, method: str) -> None:
            try:
                status, body = self._route(method)
            except _HTTPError as exc:
                status, body = exc.status, {"error": str(exc)}
            except SessionError as exc:
                status = 404 if str(exc).startswith("unknown session") else 400
                body = {"error": str(exc)}
            except Exception as exc:  # noqa: BLE001 - answer, log, keep serving
                log.exception("Ingest error on %s %s", method, self.path)
                status, body = 500, {"error": f"server error: {exc}"}
            self._send(status, body)

        def do_GET(self):  # noqa: N802
            self._handle("GET")

        def do_POST(self):  # noqa: N802
            self._handle("POST")

        def do_PUT(self):  # noqa: N802
            self._handle("PUT")

    return Handler


class IngestServer:
    """The HTTP server plus the transcription thread, both in the background."""

    def __init__(self, service: IngestService, host: str = "0.0.0.0", port: int = 18090):
        self.service = service
        self.httpd = ThreadingHTTPServer((host, port), _handler(service))
        self.httpd.daemon_threads = True
        self._stop = threading.Event()
        self._threads: list[threading.Thread] = []

    @property
    def port(self) -> int:
        return self.httpd.server_address[1]

    def start(self) -> IngestServer:
        self._threads = [
            threading.Thread(target=self.httpd.serve_forever, name="ingest-http", daemon=True),
            threading.Thread(target=self.service.run_transcriber, args=(self._stop,),
                             name="ingest-transcribe", daemon=True),
        ]
        for t in self._threads:
            t.start()
        log.info("Recording endpoint listening on port %s.", self.port)
        return self

    def stop(self) -> None:
        self._stop.set()
        self.service.wake.set()
        self.httpd.shutdown()
        self.httpd.server_close()
        for t in self._threads:
            t.join(timeout=5)
