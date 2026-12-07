import os
import stat

import pytest
from fakes import FakeResponse, FakeSession

from meetnotes import cli
from meetnotes.config import load_env_file
from meetnotes.store import Store
from meetnotes.wizard import SetupError, run_setup

ICS = "https://calendar.google.com/calendar/ical/bot%40gmail.com/private-abc/basic.ics"


class ScriptedAsk:
    """Answers prompts by substring; falls back to the default. Records every prompt."""

    def __init__(self, answers):
        self.answers = {k: list(v) if isinstance(v, list) else [v] for k, v in answers.items()}
        self.prompts = []

    def __call__(self, prompt, default, secret):
        self.prompts.append((prompt, default, secret))
        for key, values in self.answers.items():
            if key.lower() in prompt.lower():
                return values.pop(0) if len(values) > 1 else values[0]
        return default or ""


def vexa_ok(session, calendars=()):
    return (session
            .route("GET", "/meetings", json={"meetings": []})
            .route("GET", "/user/calendars", json={"calendars": list(calendars)})
            .route("POST", "/user/calendars", json={"id": 7})
            .route("PATCH", "/user/calendars/", json={"id": 7})
            .route("POST", "/user/calendars/", json={"status": "ok"})
            .route("GET", "/user/calendars/", json={"events_imported": 2}))


def anthropic_ok(session):
    return session.route("GET", "api.anthropic.com/v1/models/", json={"id": "claude-sonnet-5-5"})


BASE_ANSWERS = {
    "hosted or self-hosted": "hosted",
    "Vexa API key": "vx-key",
    "iCal": ICS,
    "Anthropic API key": "sk-ant",
    "Outputs": "markdown",
}


def test_wizard_writes_env_with_0600(tmp_path):
    env_file = tmp_path / ".env"
    s = anthropic_ok(vexa_ok(FakeSession()))
    ask = ScriptedAsk(BASE_ANSWERS)
    values = run_setup(env_file, ask, session=s, out=lambda *a: None)
    assert stat.S_IMODE(os.stat(env_file).st_mode) == 0o600
    saved = load_env_file(env_file)
    assert saved == values
    assert saved["VEXA_API_KEY"] == "vx-key"
    assert saved["VEXA_BASE_URL"] == "https://api.cloud.vexa.ai"
    assert saved["ANTHROPIC_API_KEY"] == "sk-ant"
    assert saved["MEETNOTES_SINKS"] == "markdown"
    assert saved["MEETNOTES_MODEL"] == "claude-sonnet-5-5"
    assert ICS not in env_file.read_text()  # the secret calendar address is not stored
    add = s.calls_to("POST", "/user/calendars")[0]
    assert add.json["ics_url"] == ICS and add.json["auto_join"] is True
    assert add.json["bot_name"] == "Notetaker (recording)"
    assert s.calls_to("POST", "/user/calendars/7/sync")
    secret_prompts = [p for p, _, secret in ask.prompts if secret]
    assert any("Vexa API key" in p for p in secret_prompts)
    assert any("Anthropic API key" in p for p in secret_prompts)


def test_wizard_reuses_existing_calendar(tmp_path):
    s = anthropic_ok(vexa_ok(FakeSession(), calendars=[{"id": 3, "ics_url": ICS}]))
    run_setup(tmp_path / ".env", ScriptedAsk(BASE_ANSWERS), session=s, out=lambda *a: None)
    assert [c for c in s.calls_to("POST", "/user/calendars") if c.url.endswith("/calendars")] \
        == []
    assert s.calls_to("PATCH", "/user/calendars/3")[0].json["ics_url"] == ICS
    assert s.calls_to("POST", "/user/calendars/3/sync")


def calendar_creates(s):
    return [c for c in s.calls_to("POST", "/user/calendars") if c.url.endswith("/calendars")]


def test_wizard_reuses_calendar_by_name_when_vexa_masks_the_address(tmp_path):
    # Vexa does not return the iCal address, so earlier setups can only be found by name.
    masked = {"id": "cal-1", "name": "meetnotes bot calendar", "ics_url_masked": "https://…"}
    s = anthropic_ok(vexa_ok(FakeSession(), calendars=[masked]))
    s.route("PATCH", "/user/calendars/cal-1", json=masked)
    run_setup(tmp_path / ".env", ScriptedAsk({**BASE_ANSWERS, "Bot name": "Noventis"}),
              session=s, out=lambda *a: None)
    assert calendar_creates(s) == []
    [patch] = s.calls_to("PATCH", "/user/calendars/cal-1")
    assert patch.json == {"ics_url": ICS, "bot_name": "Noventis", "auto_join": True,
                          "enabled": True}
    assert s.calls_to("POST", "/user/calendars/cal-1/sync")


def test_wizard_ignores_other_calendars_and_warns_about_copies(tmp_path):
    cals = [{"id": "mine", "name": "Work"},
            {"id": "a", "name": "meetnotes bot calendar"},
            {"id": "b", "name": "meetnotes bot calendar"},
            {"id": "c", "name": "meetnotes bot calendar"}]
    s = anthropic_ok(vexa_ok(FakeSession(), calendars=cals))
    s.route("PATCH", "/user/calendars/a", json=cals[1])
    out = []
    run_setup(tmp_path / ".env", ScriptedAsk(BASE_ANSWERS), session=s,
              out=lambda *a: out.append(" ".join(map(str, a))))
    assert calendar_creates(s) == []
    assert s.calls_to("PATCH", "/user/calendars/a")
    assert not s.calls_to("PATCH", "/user/calendars/mine")
    text = "\n".join(out)
    assert "2 more copies" in text and "b, c" in text


def test_wizard_rejects_bad_vexa_key_and_reasks(tmp_path):
    s = anthropic_ok(vexa_ok(FakeSession()))
    s.route("GET", "/meetings", responses=[
        FakeResponse(401, {"detail": "Invalid API key"}),
        FakeResponse(200, {"meetings": []}),
    ])
    out = []
    ask = ScriptedAsk({**BASE_ANSWERS, "Vexa API key": ["bad", "good"]})
    values = run_setup(tmp_path / ".env", ask, session=s, out=out.append)
    assert values["VEXA_API_KEY"] == "good"
    assert any("Invalid API key" in str(line) for line in out)
    assert sum("Vexa API key" in p for p, _, _ in ask.prompts) == 2


def test_wizard_notion_creates_database(tmp_path):
    s = anthropic_ok(vexa_ok(FakeSession()))
    s.route("POST", "/v1/databases", json={"id": "db-new"})
    ask = ScriptedAsk({**BASE_ANSWERS, "Outputs": "notion,markdown",
                       "Notion integration token": "ntn_x",
                       "database id": "",
                       "parent page": "https://www.notion.so/Team-0123456789abcdef0123456789abcdef"})
    values = run_setup(tmp_path / ".env", ask, session=s, out=lambda *a: None)
    assert values["NOTION_DATABASE_ID"] == "db-new"
    assert values["MEETNOTES_SINKS"] == "notion,markdown"
    body = s.calls_to("POST", "/v1/databases")[0].json
    assert body["parent"]["page_id"] == "0123456789abcdef0123456789abcdef"


def test_wizard_notion_finds_the_table_in_a_page(tmp_path):
    s = anthropic_ok(vexa_ok(FakeSession()))
    page = "0123456789abcdef0123456789abcdef"
    s.route("GET", f"/v1/databases/{page}", status=400, json={"message": "is a page"})
    s.route("GET", f"/v1/blocks/{page}/children", json={"results": [
        {"id": "db-9", "type": "child_database", "child_database": {"title": "Meetings"}}]})
    s.route("GET", "/v1/databases/db-9", json={
        "id": "db-9", "title": [{"plain_text": "Meetings"}],
        "properties": {"Name": {"type": "title"}, "Attendees": {"type": "people"}}})
    out = []
    ask = ScriptedAsk({**BASE_ANSWERS, "Outputs": "notion",
                       "Notion integration token": "ntn_x",
                       "database": f"https://www.notion.so/Meeting-notes-{page}"})
    values = run_setup(tmp_path / ".env", ask, session=s, out=out.append)
    assert values["NOTION_DATABASE_ID"] == "db-9"
    text = "\n".join(map(str, out))
    assert '"Meetings"' in text and "Name, Attendees" in text


LOCAL_ENV = {"VEXA_BASE_URL": "http://vexa:8056", "VEXA_API_KEY": "vx"}


def test_setup_local_skips_vexa_provider_and_folder_questions(tmp_path):
    s = vexa_ok(FakeSession())
    ask = ScriptedAsk({"iCal": ICS, "Outputs": "markdown"})
    values = run_setup(tmp_path / ".env", ask, session=s, out=lambda *a: None, env=LOCAL_ENV,
                       local=True)
    prompts = " | ".join(p for p, _, _ in ask.prompts).lower()
    for asked in ("hosted or self-hosted", "vexa api key", "provider", "markdown folder"):
        assert asked not in prompts
    assert values["MEETNOTES_PROVIDER"] == "claude-cli"
    assert values["VEXA_BASE_URL"] == "http://vexa:8056" and values["VEXA_API_KEY"] == "vx"
    assert "MEETNOTES_MARKDOWN_DIR" not in values
    assert s.calls_to("GET", "/meetings")  # the key is still checked


def test_setup_local_with_anthropic_api_key(tmp_path):
    s = anthropic_ok(vexa_ok(FakeSession()))
    ask = ScriptedAsk({"iCal": ICS, "Outputs": "markdown", "Anthropic API key": "sk-ant"})
    values = run_setup(tmp_path / ".env", ask, session=s, out=lambda *a: None,
                       env={**LOCAL_ENV, "MEETNOTES_PROVIDER": "anthropic"}, local=True)
    assert values["MEETNOTES_PROVIDER"] == "anthropic"
    assert values["ANTHROPIC_API_KEY"] == "sk-ant"
    assert not any("provider" in p.lower() for p, _, _ in ask.prompts)
    assert s.calls_to("GET", "api.anthropic.com/v1/models/")  # the key is validated


def test_setup_local_subscription_drops_a_leftover_api_key(tmp_path):
    env_file = tmp_path / ".env"
    env_file.write_text("ANTHROPIC_API_KEY=sk-old\n")
    ask = ScriptedAsk({"iCal": ICS, "Outputs": "markdown"})
    values = run_setup(env_file, ask, session=vexa_ok(FakeSession()), out=lambda *a: None,
                       env={**LOCAL_ENV, "MEETNOTES_PROVIDER": "claude-cli"}, local=True)
    assert values["MEETNOTES_PROVIDER"] == "claude-cli"
    assert "ANTHROPIC_API_KEY" not in load_env_file(env_file)


def test_setup_local_without_vexa_key_fails(tmp_path):
    ask = ScriptedAsk({"iCal": ICS})
    with pytest.raises(SetupError, match="VEXA_API_KEY"):
        run_setup(tmp_path / ".env", ask, session=FakeSession(), out=lambda *a: None,
                  env={"VEXA_BASE_URL": "http://vexa:8056"}, local=True)


@pytest.mark.parametrize("local", [False, True])
def test_setup_keeps_compose_keys(tmp_path, local):
    env_file = tmp_path / ".env"
    env_file.write_text("COMPOSE_FILE=compose.local.yml\nCOMPOSE_PROFILES=whisper\n"
                        "VEXA_API_KEY=vx\n")
    s = anthropic_ok(vexa_ok(FakeSession()))
    ask = ScriptedAsk({**BASE_ANSWERS, "iCal": ICS})
    run_setup(env_file, ask, session=s, out=lambda *a: None,
              env=LOCAL_ENV if local else {}, local=local)
    saved = load_env_file(env_file)
    assert saved["COMPOSE_FILE"] == "compose.local.yml"
    assert saved["COMPOSE_PROFILES"] == "whisper"


def groq_ok(session):
    return session.route("GET", "api.groq.com/openai/v1/models", json={"data": []})


def test_setup_asks_the_mode_first_and_defaults_to_the_bot(tmp_path):
    s = anthropic_ok(vexa_ok(FakeSession()))
    ask = ScriptedAsk(BASE_ANSWERS)
    values = run_setup(tmp_path / ".env", ask, session=s, out=lambda *a: None)
    assert "mode (" in ask.prompts[0][0].lower()
    assert values["MEETNOTES_MODE"] == "bot"
    assert "MEETNOTES_INGEST_TOKEN" not in values  # no recording endpoint
    assert not any("groq" in p.lower() for p, _, _ in ask.prompts)


def test_setup_record_mode_skips_vexa_and_the_calendar(tmp_path):
    s = groq_ok(anthropic_ok(FakeSession()))
    ask = ScriptedAsk({"Mode (": "record", "Anthropic API key": "sk-ant", "Outputs": "markdown",
                       "Groq API key": "gsk_1"})
    values = run_setup(tmp_path / ".env", ask, session=s, out=lambda *a: None)
    prompts = " | ".join(p for p, _, _ in ask.prompts).lower()
    assert "vexa" not in prompts and "ical" not in prompts
    assert not s.calls_to("GET", "/meetings")
    assert values["MEETNOTES_MODE"] == "record" and "VEXA_API_KEY" not in values
    assert values["MEETNOTES_TRANSCRIPTION_TOKEN"] == "gsk_1"
    assert len(values["MEETNOTES_INGEST_TOKEN"]) == 64
    assert s.calls_to("GET", "groq.com")[0].headers["Authorization"] == "Bearer gsk_1"


def test_setup_record_mode_rejects_a_bad_groq_key(tmp_path):
    s = anthropic_ok(FakeSession()).route("GET", "api.groq.com/openai/v1/models",
                                          responses=[FakeResponse(401, {"error": "bad key"}),
                                                     FakeResponse(200, {"data": []})])
    out = []
    ask = ScriptedAsk({"Mode (": "record", "Anthropic API key": "sk-ant", "Outputs": "markdown",
                       "Groq API key": ["gsk_bad", "gsk_good"]})
    values = run_setup(tmp_path / ".env", ask, session=s, out=out.append)
    assert values["MEETNOTES_TRANSCRIPTION_TOKEN"] == "gsk_good"
    assert any("bad key" in line for line in out)


def test_setup_both_keeps_the_ingest_token(tmp_path):
    env_file = tmp_path / ".env"
    s = groq_ok(anthropic_ok(vexa_ok(FakeSession())))
    answers = {**BASE_ANSWERS, "Mode (": "both", "Groq API key": "gsk_1"}
    run_setup(env_file, ScriptedAsk(answers), session=s, out=lambda *a: None)
    first = load_env_file(env_file)
    assert first["MEETNOTES_MODE"] == "both" and first["VEXA_API_KEY"] == "vx-key"
    run_setup(env_file, ScriptedAsk(answers), session=s, out=lambda *a: None)
    again = load_env_file(env_file)
    assert again["MEETNOTES_INGEST_TOKEN"] == first["MEETNOTES_INGEST_TOKEN"]
    assert again["MEETNOTES_TRANSCRIPTION_TOKEN"] == "gsk_1"


def test_setup_non_interactive_record_mode(tmp_path):
    s = anthropic_ok(FakeSession())
    with pytest.raises(SetupError, match="MEETNOTES_TRANSCRIPTION_TOKEN"):
        run_setup(tmp_path / ".env", None, session=s, out=lambda *a: None,
                  env={"MEETNOTES_MODE": "record", "ANTHROPIC_API_KEY": "sk"})
    values = run_setup(tmp_path / ".env", None, session=groq_ok(s), out=lambda *a: None,
                       env={"MEETNOTES_MODE": "record", "ANTHROPIC_API_KEY": "sk",
                            "MEETNOTES_TRANSCRIPTION_TOKEN": "gsk"})
    assert values["MEETNOTES_MODE"] == "record" and "VEXA_API_KEY" not in values


def test_setup_rejects_unknown_mode(tmp_path):
    with pytest.raises(SetupError, match="Unknown mode"):
        run_setup(tmp_path / ".env", ScriptedAsk({"Mode (": "zoom"}), session=FakeSession(),
                  out=lambda *a: None)


def test_setup_local_keeps_the_scripts_recording_settings(tmp_path):
    env_file = tmp_path / ".env"
    env_file.write_text("MEETNOTES_MODE=both\nMEETNOTES_INGEST_TOKEN=abc\n"
                        "MEETNOTES_TRANSCRIPTION_URL=http://groq-proxy:8080/openai/v1\n"
                        "MEETNOTES_TRANSCRIPTION_TOKEN=gsk_x\n"
                        "MEETNOTES_TRANSCRIPTION_MODEL=whisper-large-v3-turbo\n"
                        "MEETNOTES_SPEAKER_NAME=Carlos\n")
    ask = ScriptedAsk({"iCal": ICS, "Outputs": "markdown"})
    run_setup(env_file, ask, session=vexa_ok(FakeSession()), out=lambda *a: None,
              env=LOCAL_ENV, local=True)
    saved = load_env_file(env_file)
    assert saved["MEETNOTES_INGEST_TOKEN"] == "abc"
    assert saved["MEETNOTES_TRANSCRIPTION_URL"] == "http://groq-proxy:8080/openai/v1"
    assert saved["MEETNOTES_TRANSCRIPTION_TOKEN"] == "gsk_x"
    assert saved["MEETNOTES_SPEAKER_NAME"] == "Carlos"
    assert saved["MEETNOTES_MODE"] == "both"
    assert not any("groq" in p.lower() or "mode (" in p.lower() for p, _, _ in ask.prompts)


def test_setup_local_record_mode_needs_no_vexa(tmp_path):
    env_file = tmp_path / ".env"
    env_file.write_text("MEETNOTES_MODE=record\n"
                        "MEETNOTES_TRANSCRIPTION_URL=http://whisper:8000/v1\n")
    ask = ScriptedAsk({"Outputs": "markdown"})
    values = run_setup(env_file, ask, session=FakeSession(), out=lambda *a: None, local=True)
    assert values["MEETNOTES_MODE"] == "record" and "VEXA_API_KEY" not in values
    assert values["MEETNOTES_INGEST_TOKEN"]


def test_cli_setup_has_local_flag():
    assert cli.build_parser().parse_args(["setup", "--local"]).local is True
    assert cli.build_parser().parse_args(["setup"]).local is False


def test_wizard_non_interactive_lists_missing(tmp_path):
    with pytest.raises(SetupError) as exc:
        run_setup(tmp_path / ".env", None, session=FakeSession(), out=lambda *a: None,
                  env={"MEETNOTES_SINKS": "notion"})
    msg = str(exc.value)
    for key in ("VEXA_API_KEY", "ANTHROPIC_API_KEY", "NOTION_TOKEN"):
        assert key in msg
    assert not (tmp_path / ".env").exists()


def test_wizard_non_interactive_ok(tmp_path):
    s = anthropic_ok(vexa_ok(FakeSession()))
    env = {"VEXA_API_KEY": "vx", "ANTHROPIC_API_KEY": "sk", "MEETNOTES_ICS_URL": ICS}
    values = run_setup(tmp_path / ".env", None, session=s, out=lambda *a: None, env=env)
    assert values["VEXA_API_KEY"] == "vx" and values["MEETNOTES_SINKS"] == "markdown"
    assert s.calls_to("POST", "/user/calendars")


def test_doctor_nonzero_on_missing_key(clean_env, tmp_path, capsys):
    code = cli.main(["doctor", "--env-file", str(tmp_path / "none.env")])
    out = capsys.readouterr().out
    assert code != 0
    assert "✗" in out and "VEXA_API_KEY" in out


def test_status_prints_rows(clean_env, tmp_path, capsys):
    db = tmp_path / "state.db"
    store = Store(db)
    store.mark(11, "done", outputs={"markdown": "/notes/a.md"})
    store.mark(12, "failed", error="Anthropic API error (401)", attempts_inc=True)
    store.close()
    clean_env.setenv("MEETNOTES_DB_PATH", str(db))
    assert cli.main(["status", "--env-file", str(tmp_path / "none.env")]) == 0
    out = capsys.readouterr().out
    lines = out.splitlines()
    assert "MEETING" in lines[0] and "STATUS" in lines[0]
    assert any("11" in line and "done" in line and "/notes/a.md" in line for line in lines)
    assert any("12" in line and "failed" in line and "401" in line for line in lines)


def test_status_names_local_recordings(clean_env, tmp_path, capsys):
    db = tmp_path / "state.db"
    store = Store(db)
    store.mark(5, "done", outputs={"markdown": "/v.md"})
    store.mark(5, "done", outputs={"markdown": "/l.md"}, source="local")
    store.close()
    clean_env.setenv("MEETNOTES_DB_PATH", str(db))
    assert cli.main(["status", "--env-file", str(tmp_path / "none.env")]) == 0
    lines = capsys.readouterr().out.splitlines()
    assert any(line.split()[0] == "5" and "/v.md" in line for line in lines)
    assert any(line.split()[0] == "local:5" and "/l.md" in line for line in lines)


@pytest.mark.parametrize("value", ["zoom:3", "local:x", "-1", "abc"])
def test_process_rejects_bad_ids(clean_env, tmp_path, capsys, value):
    assert cli.main(["process", value, "--env-file", str(tmp_path / "none.env")]) == 2
    assert "not a meeting id" in capsys.readouterr().err


def test_process_local_recording(clean_env, tmp_path, monkeypatch, capsys):
    calls = []

    class Worker:
        def __init__(self):
            self.store = Store(tmp_path / "s.db")

        def process_meeting(self, meeting_id, force=False, source="vexa"):
            calls.append((meeting_id, force, source))
            self.store.mark(meeting_id, "done", outputs={"markdown": "/x.md"}, source=source)
            return "done"

    monkeypatch.setattr(cli, "_check_config", lambda settings: True)
    monkeypatch.setattr(cli, "_build_worker", lambda settings, **kw: Worker())
    assert cli.main(["process", "local:3", "--force",
                     "--env-file", str(tmp_path / "none.env")]) == 0
    assert calls == [(3, True, "local")]
    out = capsys.readouterr().out
    assert "Meeting local:3: done" in out and "/x.md" in out


def test_status_shows_transcript_warning(clean_env, tmp_path, capsys):
    db = tmp_path / "state.db"
    store = Store(db)
    store.mark(13, "done", outputs={"markdown": "/n.md"}, warning="Transcript has gaps")
    store.close()
    clean_env.setenv("MEETNOTES_DB_PATH", str(db))
    assert cli.main(["status", "--env-file", str(tmp_path / "none.env")]) == 0
    out = capsys.readouterr().out
    assert any("13" in line and "WARNING: Transcript has gaps" in line
               for line in out.splitlines())


def test_doctor_reports_claude_not_logged_in(clean_env, tmp_path, capsys, monkeypatch):
    from meetnotes.providers import claude_cli
    from meetnotes.providers.base import ProviderError

    def not_logged_in(runner=None):
        raise ProviderError("Claude Code is not logged in; log in first.")

    monkeypatch.setattr(cli.shutil, "which", lambda name: "/usr/local/bin/claude")
    monkeypatch.setattr(claude_cli, "check_login", not_logged_in)
    clean_env.setenv("MEETNOTES_PROVIDER", "claude-cli")
    code = cli.main(["doctor", "--env-file", str(tmp_path / "none.env")])
    out = capsys.readouterr().out
    assert code != 0
    assert any(line.startswith("✗") and "log in" in line for line in out.splitlines())


def test_status_empty(clean_env, tmp_path, capsys):
    clean_env.setenv("MEETNOTES_DB_PATH", str(tmp_path / "empty.db"))
    assert cli.main(["status", "--env-file", str(tmp_path / "none.env")]) == 0
    assert "No meetings processed yet" in capsys.readouterr().out


def test_cli_help_lists_commands(capsys):
    with pytest.raises(SystemExit) as exc:
        cli.main(["--help"])
    assert exc.value.code == 0
    out = capsys.readouterr().out
    for cmd in ("setup", "run", "process", "status", "doctor"):
        assert cmd in out


def test_run_refuses_invalid_config(clean_env, tmp_path, capsys):
    assert cli.main(["run", "--env-file", str(tmp_path / "none.env")]) == 2
    assert "VEXA_API_KEY" in capsys.readouterr().err


@pytest.mark.parametrize("value", [
    "https://www.notion.so/acme/3c4e9a27c976804a948cff4ad4285f83?v=1111aaaa2222bbbb3333cccc4444dddd",
    "https://app.notion.com/p/3c4e9a27c976804a948cff4ad4285f83?v=1111aaaa2222bbbb3333cccc4444dddd&pvs=4",
    "https://www.notion.so/acme/Meetings-3c4e9a27c976804a948cff4ad4285f83?v=1111aaaa2222bbbb3333cccc4444dddd"
    "&p=9999eeee8888ffff7777aaaa6666bbbb&pm=s",
    "https://www.notion.so/Meetings-3c4e9a27c976804a948cff4ad4285f83#9999eeee8888ffff7777aaaa6666bbbb",
    "3c4e9a27-c976-804a-948c-ff4ad4285f83",
    "  3c4e9a27c976804a948cff4ad4285f83  ",
])
def test_notion_id_uses_the_table_not_the_view(value):
    from meetnotes.wizard import notion_id

    assert notion_id(value) == "3c4e9a27c976804a948cff4ad4285f83"


def test_ingest_endpoint_is_enabled_by_its_token(clean_env, tmp_path):
    import requests

    from meetnotes.config import Settings

    off = Settings(db_path=tmp_path / "s.db")
    assert cli._local_sessions(off) is None
    on = Settings(db_path=tmp_path / "s.db", ingest_token="x" * 32, ingest_port=0)
    sessions = cli._local_sessions(on)
    assert sessions.dir == tmp_path / "recordings"
    server = cli._start_ingest(on, sessions)
    try:
        url = f"http://127.0.0.1:{server.port}/v1/ping"
        assert requests.get(url, headers={"Authorization": "Bearer " + "x" * 32},
                            timeout=5).status_code == 200
    finally:
        server.stop()
