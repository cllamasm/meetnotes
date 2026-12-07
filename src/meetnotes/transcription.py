"""Client for OpenAI-compatible speech-to-text (`POST {base}/audio/transcriptions`).

Used for local recordings: Groq by default, or the stack's `whisper` / `groq-proxy` services,
or any server speaking the same API."""

from __future__ import annotations

from dataclasses import dataclass

from meetnotes.http import error_detail, new_session

TIMEOUT = 120
# Whisper writes plausible text over silence ("Thank you.", "Subtitles by..."); segments it
# itself rates as probably not speech are dropped.
NO_SPEECH_PROB = 0.6


class TranscriptionError(Exception):
    """A transcription request failed. `retryable` is False when retrying cannot help."""

    def __init__(self, message: str, status: int | None = None):
        super().__init__(message)
        self.status = status

    @property
    def retryable(self) -> bool:
        return self.status is None or self.status in (408, 409, 425, 429) or self.status >= 500


@dataclass
class Transcript:
    segments: list[dict]  # {"start", "end", "text"} in seconds from the start of the audio
    language: str | None = None


# Whisper's verbose_json reports language names; the rest of meetnotes uses codes.
_LANGUAGE_CODES = {
    "english": "en", "spanish": "es", "french": "fr", "german": "de", "italian": "it",
    "portuguese": "pt", "catalan": "ca", "dutch": "nl", "galician": "gl", "basque": "eu",
}


def language_code(value: str | None) -> str | None:
    if not value:
        return None
    value = value.strip().lower()
    return _LANGUAGE_CODES.get(value, value)


class TranscriptionClient:
    def __init__(self, base_url: str, token: str | None, model: str, session=None):
        self.base_url = base_url.rstrip("/")
        self._token = token
        self.model = model
        # Our own User-Agent: Groq's Cloudflare rejects some default ones (see compose.local.yml).
        self.session = session or new_session()

    def _headers(self) -> dict:
        return {"Authorization": f"Bearer {self._token}"} if self._token else {}

    def transcribe(self, audio: bytes, filename: str = "audio.wav",
                   language: str | None = None) -> Transcript:
        data = {"model": self.model, "response_format": "verbose_json", "temperature": "0"}
        if language:
            data["language"] = language
        url = f"{self.base_url}/audio/transcriptions"
        try:
            resp = self.session.post(url, headers=self._headers(), data=data,
                                     files={"file": (filename, audio, "audio/wav")},
                                     timeout=TIMEOUT)
        except Exception as exc:  # requests.RequestException and friends
            raise TranscriptionError(f"Cannot reach {self.base_url}: {exc}") from exc
        if not 200 <= resp.status_code < 300:
            raise TranscriptionError(
                f"Transcription failed ({resp.status_code}): {error_detail(resp)}",
                resp.status_code,
            )
        try:
            body = resp.json()
        except ValueError as exc:
            raise TranscriptionError("Transcription answered with something that is not JSON",
                                     resp.status_code) from exc
        return parse_verbose_json(body)

    def check(self) -> None:
        """Check the URL and token: list the server's models."""
        try:
            resp = self.session.get(f"{self.base_url}/models", headers=self._headers(),
                                    timeout=30)
        except Exception as exc:  # noqa: BLE001
            raise TranscriptionError(f"Cannot reach {self.base_url}: {exc}") from exc
        if not 200 <= resp.status_code < 300:
            raise TranscriptionError(
                f"{self.base_url} answered {resp.status_code}: {error_detail(resp)}",
                resp.status_code,
            )


def parse_verbose_json(body) -> Transcript:
    """Segments with text and times from a `verbose_json` answer (or a plain `{"text"}`)."""
    if not isinstance(body, dict):
        return Transcript([])
    language = language_code(body.get("language"))
    raw = body.get("segments")
    if not isinstance(raw, list):  # servers that ignore verbose_json
        text = " ".join(str(body.get("text") or "").split())
        duration = float(body.get("duration") or 0)
        return Transcript([{"start": 0.0, "end": duration, "text": text}] if text else [],
                          language)
    segments = []
    for s in raw:
        if not isinstance(s, dict):
            continue
        text = " ".join(str(s.get("text") or "").split())
        try:
            no_speech = float(s.get("no_speech_prob") or 0)
            start = float(s.get("start") or 0)
            end = float(s.get("end") if s.get("end") is not None else start)
        except (TypeError, ValueError):
            continue
        if text and no_speech < NO_SPEECH_PROB:
            segments.append({"start": start, "end": max(start, end), "text": text})
    return Transcript(segments, language)
