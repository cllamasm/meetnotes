"""Test doubles. No test in this suite talks to the network."""

from __future__ import annotations

import json as jsonlib
from dataclasses import dataclass, field
from typing import Any

import requests


class FakeResponse:
    def __init__(self, status_code: int = 200, json: Any = None, text: str | None = None):
        self.status_code = status_code
        self._json = json
        self.text = text if text is not None else (jsonlib.dumps(json) if json is not None else "")

    @property
    def ok(self) -> bool:
        return 200 <= self.status_code < 300

    def json(self):
        if self._json is None:
            raise ValueError("no json body")
        return self._json

    def raise_for_status(self):
        if not self.ok:
            err = requests.HTTPError(f"{self.status_code} error")
            err.response = self
            raise err


@dataclass
class Call:
    method: str
    url: str
    headers: dict
    params: dict | None
    json: Any
    data: Any = None
    files: Any = None


@dataclass
class _Route:
    method: str
    fragment: str
    responses: list  # FakeResponse or callables(call) -> FakeResponse
    repeat_last: bool = True


@dataclass
class FakeSession:
    """Minimal requests.Session stand-in.

    session.route("GET", "/meetings", json={...})   # match by substring of the URL
    Routes are checked newest-first; several responses on one route are returned in order.
    """

    routes: list[_Route] = field(default_factory=list)
    calls: list[Call] = field(default_factory=list)
    headers: dict = field(default_factory=dict)

    def route(self, method: str, fragment: str, json: Any = None, status: int = 200,
              text: str | None = None, responses: list | None = None):
        resp = responses or [FakeResponse(status, json, text)]
        self.routes.insert(0, _Route(method.upper(), fragment, list(resp)))
        return self

    def request(self, method, url, headers=None, params=None, json=None, timeout=None, **kw):
        call = Call(method.upper(), url, {**self.headers, **(headers or {})}, params, json,
                    kw.get("data"), kw.get("files"))
        self.calls.append(call)
        for r in self.routes:
            if r.method == call.method and r.fragment in url:
                resp = r.responses[0] if len(r.responses) == 1 else r.responses.pop(0)
                return resp(call) if callable(resp) else resp
        return FakeResponse(404, {"detail": f"no fake route for {method} {url}"})

    def get(self, url, **kw):
        return self.request("GET", url, **kw)

    def post(self, url, **kw):
        return self.request("POST", url, **kw)

    def patch(self, url, **kw):
        return self.request("PATCH", url, **kw)

    def calls_to(self, method: str, fragment: str) -> list[Call]:
        return [c for c in self.calls if c.method == method.upper() and fragment in c.url]


class FakeTranscriber:
    """Stand-in for meetnotes.transcription.TranscriptionClient.

    Each call returns one segment per second of `text_for(audio)` words, or raises the next
    error queued in `errors` (an exception instance)."""

    def __init__(self, text="hello there", language="en", errors=None):
        self.text = text
        self.language = language
        self.errors = list(errors or [])
        self.calls: list[dict] = []

    def transcribe(self, audio: bytes, filename: str = "audio.wav", language=None):
        from meetnotes.transcription import Transcript

        self.calls.append({"bytes": len(audio), "filename": filename, "language": language})
        if self.errors:
            raise self.errors.pop(0)
        text = self.text(audio) if callable(self.text) else self.text
        segs = [{"start": 1.0, "end": 4.0, "text": text}] if text else []
        return Transcript(segs, language or self.language)

    def check(self):
        if self.errors:
            raise self.errors.pop(0)
