import os
import stat

from meetnotes.config import Settings, load_env_file, write_env_file


def test_env_file_parsing(tmp_path):
    f = tmp_path / ".env"
    f.write_text(
        '# comment\n\nVEXA_API_KEY="abc 123"\nexport NOTION_TOKEN=secret_x\n'
        "MEETNOTES_MODEL='claude-x'\nLOG_LEVEL=DEBUG # trailing comment\n"
    )
    v = load_env_file(f)
    assert v == {
        "VEXA_API_KEY": "abc 123",
        "NOTION_TOKEN": "secret_x",
        "MEETNOTES_MODEL": "claude-x",
        "LOG_LEVEL": "DEBUG",
    }


def test_missing_env_file_is_empty(tmp_path):
    assert load_env_file(tmp_path / "nope") == {}


def test_env_overrides_file(tmp_path):
    f = tmp_path / ".env"
    f.write_text("VEXA_API_KEY=from_file\nMEETNOTES_MIN_WORDS=10\n")
    s = Settings.from_env(env={"VEXA_API_KEY": "from_env"}, env_file=f)
    assert s.vexa_api_key == "from_env"
    assert s.min_words == 10


def test_sinks_comma_list():
    s = Settings.from_env(env={"MEETNOTES_SINKS": "Notion, markdown"}, env_file=None)
    assert s.sinks == ["notion", "markdown"]


def test_defaults():
    s = Settings.from_env(env={}, env_file=None)
    assert s.vexa_base_url == "https://api.cloud.vexa.ai"
    assert s.model == "claude-sonnet-5-5"
    assert s.poll_interval == 60 and s.min_words == 50 and s.lookback_days == 2
    assert s.gap_minutes == 5


def test_gap_minutes_from_env():
    assert Settings.from_env(env={"MEETNOTES_GAP_MINUTES": "12"}, env_file=None).gap_minutes == 12


def test_validate_for_run_reports_missing_anthropic_key():
    s = Settings.from_env(env={"VEXA_API_KEY": "k"}, env_file=None)
    problems = s.validate_for_run()
    assert any("ANTHROPIC_API_KEY" in p for p in problems)


def test_validate_for_run_reports_missing_notion_db_when_notion_sink():
    s = Settings.from_env(
        env={"VEXA_API_KEY": "k", "ANTHROPIC_API_KEY": "a",
             "MEETNOTES_SINKS": "notion", "NOTION_TOKEN": "t"},
        env_file=None,
    )
    assert [p for p in s.validate_for_run() if "NOTION_DATABASE_ID" in p]


def test_valid_config_has_no_problems():
    s = Settings.from_env(
        env={"VEXA_API_KEY": "k", "ANTHROPIC_API_KEY": "a", "MEETNOTES_SINKS": "markdown"},
        env_file=None,
    )
    assert s.validate_for_run() == []


def test_write_env_file_is_private_and_roundtrips(tmp_path):
    f = tmp_path / ".env"
    write_env_file(f, {"VEXA_API_KEY": "a b#c", "EMPTY": "", "LOG_LEVEL": "INFO"})
    assert stat.S_IMODE(os.stat(f).st_mode) == 0o600
    assert load_env_file(f) == {"VEXA_API_KEY": "a b#c", "LOG_LEVEL": "INFO"}
