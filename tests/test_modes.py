"""MEETNOTES_MODE: the meeting bot, recordings from your computer, or both."""

import pytest
from fakes import FakeSession

from meetnotes import cli
from meetnotes.config import Settings

TOKEN = "t" * 32


@pytest.mark.parametrize("env,bot,record", [
    ({}, True, False),                                         # nothing set up yet: bot
    ({"VEXA_API_KEY": "vx"}, True, False),                     # installs from before modes
    ({"VEXA_API_KEY": "vx", "MEETNOTES_INGEST_TOKEN": TOKEN}, True, True),
    ({"MEETNOTES_INGEST_TOKEN": TOKEN}, False, True),
    ({"MEETNOTES_MODE": "bot", "MEETNOTES_INGEST_TOKEN": TOKEN}, True, False),
    ({"MEETNOTES_MODE": "Record", "VEXA_API_KEY": "vx"}, False, True),
    ({"MEETNOTES_MODE": "both"}, True, True),
])
def test_mode_decides_what_is_enabled(env, bot, record):
    s = Settings.from_env(env=env, env_file=None)
    assert (s.bot_enabled, s.record_enabled) == (bot, record)


def problems(**kw):
    return " ".join(Settings(sinks=["markdown"], **kw).validate_for_run())


def test_record_mode_needs_no_vexa():
    assert problems(mode="record", ingest_token=TOKEN, transcription_token="gsk",
                    anthropic_api_key="sk") == ""


def test_record_mode_needs_token_and_transcription_key():
    p = problems(mode="record", anthropic_api_key="sk")
    assert "MEETNOTES_INGEST_TOKEN" in p and "MEETNOTES_TRANSCRIPTION_TOKEN" in p
    assert "VEXA_API_KEY" not in p
    # local Whisper needs no key
    assert problems(mode="record", ingest_token=TOKEN, anthropic_api_key="sk",
                    transcription_url="http://whisper:8000/v1") == ""


def test_bot_and_both_need_vexa():
    assert "VEXA_API_KEY" in problems(mode="bot", anthropic_api_key="sk")
    p = problems(mode="both", anthropic_api_key="sk")
    assert "VEXA_API_KEY" in p and "MEETNOTES_INGEST_TOKEN" in p


def test_unknown_mode():
    assert "MEETNOTES_MODE 'zoom'" in problems(mode="zoom")


def test_worker_follows_the_mode(tmp_path):
    base = {"db_path": tmp_path / "s.db", "ingest_token": TOKEN, "anthropic_api_key": "sk"}
    w = cli._build_worker(Settings(mode="record", **base))
    assert w.vexa is None and w.local is not None
    w = cli._build_worker(Settings(mode="bot", vexa_api_key="vx", **base))
    assert w.vexa is not None and w.local is None
    w = cli._build_worker(Settings(mode="both", vexa_api_key="vx", **base))
    assert w.vexa is not None and w.local is not None


def test_record_mode_worker_never_calls_vexa(tmp_path):
    w = cli._build_worker(Settings(mode="record", db_path=tmp_path / "s.db",
                                   ingest_token=TOKEN, anthropic_api_key="sk"))
    w.tick()  # no Vexa to poll, nothing recorded: does nothing
    assert w.process_meeting(5) == "failed"
    assert "MEETNOTES_MODE=record" in w.store.get(5)["error"]


def test_doctor_skips_what_the_mode_does_not_use(clean_env):
    s = FakeSession().route("GET", "/models", json={"data": []})
    lines = []
    cli.doctor(Settings(mode="record", ingest_token=TOKEN, transcription_token="gsk",
                        anthropic_api_key="sk", sinks=[]), session=s, out=lines.append)
    text = "\n".join(lines)
    assert "· The meeting bot is off" in text and "Vexa" not in text.replace(
        "The meeting bot is off", "")
    assert "✓ Transcription for recordings works" in text
    lines = []
    cli.doctor(Settings(mode="bot", vexa_api_key="vx", ingest_token=TOKEN, sinks=[]),
               session=FakeSession().route("GET", "/meetings", json={"meetings": []})
               .route("GET", "/user/calendars", json={"calendars": []}),
               out=lines.append)
    assert "· Recording from your computer is off (MEETNOTES_MODE=bot)" in lines
    assert not any("Transcription" in line for line in lines)
