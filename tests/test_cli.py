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
    assert s.calls_to("POST", "/user/calendars/3/sync")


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


@pytest.fixture
def clean_env(monkeypatch, tmp_path):
    for key in list(os.environ):
        if key.startswith(("VEXA_", "MEETNOTES_", "ANTHROPIC_", "NOTION_")) or key == "LOG_LEVEL":
            monkeypatch.delenv(key, raising=False)
    monkeypatch.chdir(tmp_path)
    return monkeypatch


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
