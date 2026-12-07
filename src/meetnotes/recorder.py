"""`meetnotes record`: record this computer's microphone and system audio, send it to meetnotes.

Two tracks are recorded side by side: `mic` (you) and `system` (what the computer plays, i.e.
everyone else in the call). Each is cut into WAV chunks (16 kHz, mono, 16-bit) of about 30
seconds that are written to a spool folder on disk first, then uploaded to the ingest
endpoint of the meetnotes container. A chunk is deleted from the spool only once the
endpoint has it, so nothing is lost if the container is down: the uploads are retried, and
`meetnotes record --flush` sends whatever is left later.

This module needs no Groq, Anthropic or Notion keys: only the ingest URL and token.
"""

from __future__ import annotations

import io
import json
import logging
import math
import os
import shutil
import sys
import threading
import time
import uuid as uuidlib
import wave
from array import array
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import Protocol

from meetnotes.http import DEFAULT_TIMEOUT, error_detail, new_session

log = logging.getLogger("meetnotes.record")

RATE = 16000
CHUNK_SECONDS = 30
POLL_SECONDS = 0.1
# A source this far behind the clock delivered nothing (a loopback or monitor while nothing
# plays: Windows and PulseAudio send no data then): the gap is filled with silence so both
# tracks keep the same timeline. Devices deliver in blocks of well under a second.
MAX_LAG_SECONDS = 1.0
# A chunk whose loudest half second is below this RMS (int16, about -47 dBFS) is sent marked
# silent and not transcribed: Whisper invents text over silence.
SILENCE_RMS = 150
UPLOAD_RETRY_SECONDS = (2, 5, 10, 30, 60)
FINISH_TIMEOUT_SECONDS = 120


def utcnow() -> datetime:
    return datetime.now(UTC)


def state_dir() -> Path:
    """Per-user folder for the spool and the stop file."""
    override = os.environ.get("MEETNOTES_STATE_DIR")
    if override:
        return Path(override)
    if sys.platform == "win32":
        return Path(os.environ.get("LOCALAPPDATA") or Path.home() / "AppData" / "Local") \
            / "meetnotes"
    if sys.platform == "darwin":
        return Path.home() / "Library" / "Application Support" / "meetnotes"
    return Path(os.environ.get("XDG_STATE_HOME") or Path.home() / ".local" / "state") \
        / "meetnotes"


# -- audio ---------------------------------------------------------------------------------

class AudioSource(Protocol):
    """Mono 16-bit PCM at RATE. `read` returns what is available now (maybe nothing)."""

    def start(self) -> None: ...

    def read(self) -> bytes: ...

    def close(self) -> None: ...


def wav_bytes(pcm: bytes, rate: int = RATE) -> bytes:
    buf = io.BytesIO()
    with wave.open(buf, "wb") as w:
        w.setnchannels(1)
        w.setsampwidth(2)
        w.setframerate(rate)
        w.writeframes(pcm)
    return buf.getvalue()


def is_silent(pcm: bytes, rate: int = RATE, threshold: int = SILENCE_RMS) -> bool:
    samples = array("h")
    samples.frombytes(pcm[: len(pcm) - len(pcm) % 2])
    if sys.byteorder == "big":
        samples.byteswap()
    window = max(1, rate // 2)
    for i in range(0, len(samples), window):
        part = samples[i:i + window]
        if math.sqrt(sum(x * x for x in part) / len(part)) >= threshold:
            return False
    return True


# -- the ingest endpoint -------------------------------------------------------------------

class IngestError(Exception):
    def __init__(self, message: str, status: int | None = None):
        super().__init__(message)
        self.status = status

    @property
    def fatal(self) -> bool:
        """Retrying cannot help (wrong token, a request the endpoint refuses)."""
        return self.status is not None and 400 <= self.status < 500 and self.status != 408


class IngestClient:
    def __init__(self, base_url: str, token: str, session=None):
        self.base_url = base_url.rstrip("/")
        self._token = token
        self.session = session or new_session()

    def _call(self, method: str, path: str, **kw) -> dict:
        try:
            resp = self.session.request(
                method, f"{self.base_url}{path}",
                headers={"Authorization": f"Bearer {self._token}"},
                timeout=DEFAULT_TIMEOUT, **kw)
        except Exception as exc:  # requests.RequestException and friends
            raise IngestError(f"meetnotes is not answering at {self.base_url}: {exc}") from exc
        if not 200 <= resp.status_code < 300:
            raise IngestError(f"{method} {path} failed ({resp.status_code}): "
                              f"{error_detail(resp)}", resp.status_code)
        try:
            return resp.json()
        except ValueError:
            return {}

    def ping(self) -> None:
        self._call("GET", "/v1/ping")

    def create_session(self, info: dict) -> dict:
        return self._call("POST", "/v1/sessions", json=info)

    def put_chunk(self, uuid: str, track: str, idx: int, offset: float, silent: bool,
                  audio: bytes) -> dict:
        query = {"offset": f"{offset:.3f}", "silent": "1" if silent else "0"}
        return self._call("PUT", f"/v1/sessions/{uuid}/chunks/{track}/{idx}", params=query,
                          data=audio)

    def finish(self, uuid: str, ended_at: str) -> dict:
        return self._call("POST", f"/v1/sessions/{uuid}/finish", json={"ended_at": ended_at})


# -- the spool -----------------------------------------------------------------------------

def _write_atomic(path: Path, data: bytes) -> None:
    tmp = path.with_name(path.name + ".tmp")
    tmp.write_bytes(data)
    os.replace(tmp, path)


class Spool:
    """One folder per recording: session.json, <track>-<index>.wav + .json, finish.json."""

    def __init__(self, root: Path):
        self.root = Path(root)

    def new_session(self, info: dict) -> Path:
        folder = self.root / info["id"]
        folder.mkdir(parents=True, exist_ok=True)
        _write_atomic(folder / "session.json", json.dumps(info).encode())
        return folder

    def add_chunk(self, folder: Path, track: str, idx: int, offset: float, pcm: bytes) -> None:
        name = f"{track}-{idx:05d}"
        meta = {"track": track, "idx": idx, "offset": offset, "silent": is_silent(pcm)}
        _write_atomic(folder / f"{name}.json", json.dumps(meta).encode())
        _write_atomic(folder / f"{name}.wav", wav_bytes(pcm))

    def mark_finished(self, folder: Path, ended_at: datetime) -> None:
        _write_atomic(folder / "finish.json",
                      json.dumps({"ended_at": ended_at.isoformat()}).encode())

    def sessions(self) -> list[Path]:
        if not self.root.is_dir():
            return []
        return sorted(p for p in self.root.iterdir() if (p / "session.json").is_file())

    @staticmethod
    def chunks(folder: Path) -> list[tuple[Path, dict]]:
        out = []
        for wav in sorted(folder.glob("*.wav")):
            try:
                meta = json.loads(wav.with_suffix(".json").read_text())
            except (OSError, ValueError):
                continue
            out.append((wav, meta))
        return sorted(out, key=lambda c: (c[1]["offset"], c[1]["track"]))


@dataclass
class _Upload:
    sent: int = 0
    waiting: int = 0
    finished: list[str] = field(default_factory=list)
    error: str | None = None


class Uploader:
    """Sends every spooled recording to the endpoint; deletes what was received."""

    def __init__(self, client: IngestClient, spool: Spool,
                 sleep: Callable[[float], None] = time.sleep, out=print):
        self.client = client
        self.spool = spool
        self.sleep = sleep
        self.out = out
        self._announced: set[str] = set()
        self._down = False

    def _send_folder(self, folder: Path, status: _Upload, finish: bool) -> None:
        info = json.loads((folder / "session.json").read_text())
        uuid = info["id"]
        if uuid not in self._announced:
            self.client.create_session(info)  # idempotent
            self._announced.add(uuid)
        for wav, meta in self.spool.chunks(folder):
            self.client.put_chunk(uuid, meta["track"], meta["idx"], meta["offset"],
                                  meta["silent"], wav.read_bytes())
            wav.unlink()
            wav.with_suffix(".json").unlink(missing_ok=True)
            status.sent += 1
        finish_file = folder / "finish.json"
        if finish and finish_file.is_file():
            ended = json.loads(finish_file.read_text())["ended_at"]
            body = self.client.finish(uuid, ended)
            shutil.rmtree(folder, ignore_errors=True)
            status.finished.append(f"local:{body.get('local_id', '?')}")

    def send_all(self, finish: bool = True) -> _Upload:
        """One pass over the spool. Network errors leave the rest for the next pass."""
        status = _Upload()
        for folder in self.spool.sessions():
            try:
                self._send_folder(folder, status, finish)
            except IngestError as exc:
                status.error = str(exc)
                if exc.fatal:
                    raise
                if not self._down:
                    self.out(f"! {exc}. Audio is kept on disk and sent when meetnotes answers.")
                    self._down = True
                break
            else:
                if self._down:
                    self.out("✓ meetnotes answers again; sending the audio kept on disk.")
                    self._down = False
        status.waiting = sum(len(self.spool.chunks(f)) for f in self.spool.sessions())
        return status

    def drain(self, timeout: float, clock: Callable[[], float] = time.monotonic) -> _Upload:
        """Retry until the spool is empty or `timeout` seconds pass."""
        deadline = clock() + timeout
        attempt = 0
        while True:
            status = self.send_all()
            if not self.spool.sessions() or clock() >= deadline:
                return status
            self.sleep(UPLOAD_RETRY_SECONDS[min(attempt, len(UPLOAD_RETRY_SECONDS) - 1)])
            attempt += 1


# -- recording -----------------------------------------------------------------------------

class _Track(threading.Thread):
    """Reads one source and cuts it into chunks on the recording's timeline."""

    def __init__(self, name: str, source: AudioSource, on_chunk, stop: threading.Event,
                 chunk_seconds: int, clock: Callable[[], float]):
        super().__init__(name=f"record-{name}", daemon=True)
        self.track = name
        self.source = source
        self.on_chunk = on_chunk
        self.stop_event = stop
        self.chunk_bytes = chunk_seconds * RATE * 2
        self.clock = clock
        self.error: BaseException | None = None

    def run(self) -> None:
        buf = bytearray()
        idx = 0
        received = 0  # bytes of audio so far, on this track's timeline
        try:
            self.source.start()
            t0 = self.clock()
            while True:
                stopping = self.stop_event.is_set()
                data = b"" if stopping else self.source.read()
                behind = int((self.clock() - t0) * RATE) * 2 - received - len(data)
                # While recording, fill a stall; when stopping, fill up to now, so both
                # tracks end at the same time.
                if behind > (0 if stopping else MAX_LAG_SECONDS * RATE * 2):
                    pad = behind - behind % 2
                    buf += b"\0" * pad
                    received += pad
                buf += data
                received += len(data)
                while len(buf) >= self.chunk_bytes:
                    self.on_chunk(self.track, idx, idx * self.chunk_bytes / 2 / RATE,
                                  bytes(buf[:self.chunk_bytes]))
                    del buf[:self.chunk_bytes]
                    idx += 1
                if stopping:
                    break
                if not data:
                    time.sleep(POLL_SECONDS)
            if len(buf) >= RATE * 2:  # the last partial chunk, if at least a second long
                self.on_chunk(self.track, idx, idx * self.chunk_bytes / 2 / RATE, bytes(buf))
        except BaseException as exc:  # noqa: BLE001 - reported by the recorder
            self.error = exc
            self.stop_event.set()
        finally:
            try:
                self.source.close()
            except Exception:  # noqa: BLE001
                pass


class Recorder:
    def __init__(self, client: IngestClient, sources: dict[str, AudioSource], spool: Spool,
                 info: dict, stop: threading.Event | None = None,
                 chunk_seconds: int = CHUNK_SECONDS, now: Callable[[], datetime] = utcnow,
                 clock: Callable[[], float] = time.monotonic, out=print,
                 upload_every: float = 5.0, finish_timeout: float = FINISH_TIMEOUT_SECONDS):
        self.client = client
        self.sources = sources
        self.spool = spool
        self.info = info
        self.stop = stop or threading.Event()
        self.chunk_seconds = chunk_seconds
        self.now = now
        self.clock = clock
        self.out = out
        self.upload_every = upload_every
        self.finish_timeout = finish_timeout
        self.uploader = Uploader(client, spool, out=out)
        self.folder: Path | None = None
        self._lock = threading.Lock()

    def _on_chunk(self, track: str, idx: int, offset: float, pcm: bytes) -> None:
        with self._lock:
            self.spool.add_chunk(self.folder, track, idx, offset, pcm)

    def run(self, should_stop: Callable[[], bool] = lambda: False) -> _Upload:
        """Record until `stop` is set (or `should_stop()`), then send everything and finish."""
        self.folder = self.spool.new_session(self.info)
        tracks = [_Track(name, src, self._on_chunk, self.stop, self.chunk_seconds, self.clock)
                  for name, src in self.sources.items()]
        for t in tracks:
            t.start()
        last_upload = self.clock()
        try:
            while not self.stop.is_set():
                if should_stop():
                    break
                if self.clock() - last_upload >= self.upload_every:
                    self.uploader.send_all(finish=False)
                    last_upload = self.clock()
                self.stop.wait(0.2)
        finally:
            self.stop.set()
            for t in tracks:
                t.join(timeout=10)
            self.spool.mark_finished(self.folder, self.now())
        errors = [f"{t.track}: {t.error}" for t in tracks if t.error]
        if errors:
            self.out("! Recording stopped by an audio error: " + "; ".join(errors))
        return self.uploader.drain(self.finish_timeout)


def new_session_info(title: str | None, language: str | None, speaker: str,
                     now: datetime | None = None) -> dict:
    """What the endpoint is told about a new recording. A calendar lookup (title, attendees)
    would add `event` and `participants` here."""
    info = {"id": str(uuidlib.uuid4()), "started_at": (now or utcnow()).isoformat(),
            "speakers": {"mic": speaker, "system": "Others"}}
    if title:
        info["title"] = title
    if language:
        info["language"] = language
    return info


# -- stop from another terminal ------------------------------------------------------------

def stop_file() -> Path:
    return state_dir() / "stop-request"


def running_file() -> Path:
    return state_dir() / "recording.json"


def request_stop() -> bool:
    """Ask a running `meetnotes record` to stop. False if none is running."""
    if not running_file().is_file():
        return False
    stop_file().parent.mkdir(parents=True, exist_ok=True)
    stop_file().write_text(str(time.time()))
    return True
