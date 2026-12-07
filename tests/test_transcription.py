import pytest
from fakes import FakeSession

from meetnotes.config import Settings
from meetnotes.http import USER_AGENT, new_session
from meetnotes.transcription import TranscriptionClient, TranscriptionError, parse_verbose_json

VERBOSE = {
    "task": "transcribe", "language": "Spanish", "duration": 30.0, "text": "Hola. Gracias.",
    "segments": [
        {"id": 0, "start": 0.5, "end": 3.2, "text": "  Hola,  ¿qué tal? ", "no_speech_prob": 0.01},
        {"id": 1, "start": 25.0, "end": 30.0, "text": "Gracias.", "no_speech_prob": 0.92},
        {"id": 2, "start": 4.0, "end": 4.0, "text": "   ", "no_speech_prob": 0.0},
    ],
}


def client(session, token="gsk_test"):
    return TranscriptionClient("https://api.groq.com/openai/v1/", token,
                               "whisper-large-v3-turbo", session=session)


def test_transcribe_sends_openai_request_and_parses_segments():
    s = FakeSession(headers={"User-Agent": USER_AGENT})
    s.route("POST", "/audio/transcriptions", json=VERBOSE)
    t = client(s).transcribe(b"RIFF...", "me-3.wav", language="es")
    call = s.calls[0]
    assert call.url == "https://api.groq.com/openai/v1/audio/transcriptions"
    assert call.headers["Authorization"] == "Bearer gsk_test"
    assert call.headers["User-Agent"].startswith("meetnotes/")
    assert call.data == {"model": "whisper-large-v3-turbo", "response_format": "verbose_json",
                         "temperature": "0", "language": "es"}
    assert call.files["file"] == ("me-3.wav", b"RIFF...", "audio/wav")
    # the hallucinated "Gracias." over silence and the empty segment are dropped
    assert t.segments == [{"start": 0.5, "end": 3.2, "text": "Hola, ¿qué tal?"}]
    assert t.language == "es"


def test_default_session_has_meetnotes_user_agent():
    assert new_session().headers["User-Agent"] == USER_AGENT
    assert "urllib" not in USER_AGENT and "python" not in USER_AGENT.lower()


def test_no_token_and_no_language_are_left_out():
    s = FakeSession().route("POST", "/audio/transcriptions", json={"text": "hi", "duration": 2})
    t = client(s, token=None).transcribe(b"x")
    assert "Authorization" not in s.calls[0].headers
    assert "language" not in s.calls[0].data
    assert t.segments == [{"start": 0.0, "end": 2.0, "text": "hi"}]  # plain-text answers too


@pytest.mark.parametrize("status,retryable", [(429, True), (503, True), (401, False),
                                              (413, False)])
def test_errors_say_whether_to_retry(status, retryable):
    s = FakeSession().route("POST", "/audio/transcriptions", status=status,
                            json={"error": {"message": "nope"}})
    with pytest.raises(TranscriptionError) as exc:
        client(s).transcribe(b"x")
    assert exc.value.status == status and exc.value.retryable is retryable
    assert "nope" in str(exc.value)


def test_network_error_is_retryable():
    class Down:
        headers: dict = {}

        def post(self, *a, **kw):
            raise ConnectionError("refused")

    with pytest.raises(TranscriptionError) as exc:
        client(Down()).transcribe(b"x")
    assert exc.value.retryable and "refused" in str(exc.value)


def test_check_lists_models():
    s = FakeSession().route("GET", "/models", json={"data": []})
    client(s).check()
    bad = FakeSession().route("GET", "/models", status=401, json={"error": "invalid key"})
    with pytest.raises(TranscriptionError, match="invalid key"):
        client(bad).check()


def test_parse_handles_garbage():
    assert parse_verbose_json(None).segments == []
    assert parse_verbose_json({"segments": [None, {"start": "x", "text": "a"}]}).segments == []


def test_settings_defaults_and_overrides(tmp_path):
    s = Settings.from_env(env={}, env_file=None)
    assert s.transcription_url == "https://api.groq.com/openai/v1"
    assert s.transcription_model == "whisper-large-v3-turbo"
    assert s.ingest_port == 18090 and s.ingest_url == "http://127.0.0.1:18090"
    assert s.speaker_name == "Me" and s.ingest_token is None
    assert s.recordings_path.name == "recordings"
    s = Settings.from_env(env={"MEETNOTES_TRANSCRIPTION_URL": "http://whisper:8000/v1/",
                               "MEETNOTES_SPEAKER_NAME": "Carlos",
                               "MEETNOTES_RECORDINGS_DIR": str(tmp_path)}, env_file=None)
    assert s.transcription_url == "http://whisper:8000/v1"
    assert s.speaker_name == "Carlos" and s.recordings_path == tmp_path
    assert Settings(ingest_port=19000).ingest_url == "http://127.0.0.1:19000"
