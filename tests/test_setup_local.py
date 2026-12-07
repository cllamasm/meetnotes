"""Tests for the helper functions in scripts/setup-local.sh (sourced in bash, no Docker)."""

import os
import re
import stat
import subprocess
from pathlib import Path

import pytest

from meetnotes.config import load_env_file

SCRIPT = Path(__file__).resolve().parents[1] / "scripts" / "setup-local.sh"


@pytest.fixture
def sh(tmp_path):
    """Run `source setup-local.sh; <command>` with ENV_FILE/VEXA_ENV in tmp_path."""
    env_file, vexa_env = tmp_path / ".env", tmp_path / "vexa.env"

    def run(command, path_prepend=None, check=True):
        env = {**os.environ, "ENV_FILE": str(env_file), "VEXA_ENV": str(vexa_env)}
        if path_prepend:
            env["PATH"] = f"{path_prepend}:{env['PATH']}"
        proc = subprocess.run(["bash", "-c", f'source "{SCRIPT}" && {command}'],
                              capture_output=True, text=True, env=env)
        if check and proc.returncode != 0:
            raise AssertionError(proc.stderr)
        return proc

    run.env_file, run.vexa_env = env_file, vexa_env
    return run


def mode(path):
    return stat.S_IMODE(path.stat().st_mode)


def test_sourcing_does_not_run_main(sh):
    assert sh("true").stdout == ""


def test_env_set_adds_and_replaces_and_keeps_0600(sh):
    sh('env_set "$ENV_FILE" A one && env_set "$ENV_FILE" B "x/y&z" && env_set "$ENV_FILE" A two')
    assert load_env_file(sh.env_file) == {"A": "two", "B": "x/y&z"}
    assert mode(sh.env_file) == 0o600
    assert sh('env_get "$ENV_FILE" B').stdout == "x/y&z"
    assert sh('env_get "$ENV_FILE" MISSING').stdout == ""


def test_env_unset(sh):
    sh('env_set "$ENV_FILE" A 1 && env_set "$ENV_FILE" B 2 && env_unset "$ENV_FILE" A')
    assert load_env_file(sh.env_file) == {"B": "2"}


def test_ensure_secret_keeps_existing_value(sh):
    sh.vexa_env.write_text("ADMIN_API_TOKEN=abc\n")
    sh('ensure_secret "$VEXA_ENV" ADMIN_API_TOKEN && ensure_secret "$VEXA_ENV" INTERNAL_API_SECRET')
    values = load_env_file(sh.vexa_env)
    assert values["ADMIN_API_TOKEN"] == "abc"
    assert re.fullmatch(r"[0-9a-f]{64}", values["INTERNAL_API_SECRET"])
    first = values["INTERNAL_API_SECRET"]
    sh('ensure_secret "$VEXA_ENV" INTERNAL_API_SECRET')
    assert load_env_file(sh.vexa_env)["INTERNAL_API_SECRET"] == first


def test_write_vexa_secrets_derives_every_name_and_is_stable(sh):
    sh("write_vexa_secrets")
    v = load_env_file(sh.vexa_env)
    assert v["DB_PASSWORD"] == v["POSTGRES_PASSWORD"]
    assert v["ADMIN_TOKEN"] == v["ADMIN_API_TOKEN"]
    assert v["MINIO_ACCESS_KEY"] == v["MINIO_ROOT_USER"]
    assert v["MINIO_SECRET_KEY"] == v["MINIO_ROOT_PASSWORD"]
    assert v["MC_HOST_local"] == (f"http://{v['MINIO_ROOT_USER']}:{v['MINIO_ROOT_PASSWORD']}"
                                  "@minio:9000")
    for key in ("INTERNAL_API_SECRET", "VEXA_DISPATCH_SIGNING_KEY", "BOT_S3_SECRET_KEY"):
        assert re.fullmatch(r"[0-9a-f]{64}", v[key])
    # The bot's own MinIO user (limited to userdata/), never the root credentials.
    assert v["BOT_S3_ACCESS_KEY"] == "meetnotes-bot"
    assert v["BOT_S3_SECRET_KEY"] != v["MINIO_ROOT_PASSWORD"]
    assert "BOT_AUTHENTICATED" not in v
    before = sh.vexa_env.read_bytes()
    sh("write_vexa_secrets")
    assert sh.vexa_env.read_bytes() == before
    assert mode(sh.vexa_env) == 0o600


def test_transcription_groq(sh):
    sh("set_transcription groq gsk_123")
    v, e = load_env_file(sh.vexa_env), load_env_file(sh.env_file)
    # Through the groq-proxy container: Groq's Cloudflare rejects Vexa's Python user agent.
    assert v["TRANSCRIPTION_SERVICE_URL"] == "http://groq-proxy:8080/openai"
    assert v["TRANSCRIPTION_SERVICE_TOKEN"] == "gsk_123"
    assert v["TRANSCRIPTION_MODEL"] == "whisper-large-v3-turbo"
    assert e["COMPOSE_PROFILES"] == "bot,groq"


def test_transcription_local(sh):
    sh("set_transcription local")
    v, e = load_env_file(sh.vexa_env), load_env_file(sh.env_file)
    assert v["TRANSCRIPTION_SERVICE_URL"] == "http://whisper:8000"
    assert "TRANSCRIPTION_SERVICE_TOKEN" not in v and "TRANSCRIPTION_MODEL" not in v
    assert v["WHISPER__MODEL"] == "Systran/faster-whisper-small"
    assert e["COMPOSE_PROFILES"] == "bot,whisper"


def test_transcription_custom(sh):
    sh("set_transcription groq gsk_1"
       " && set_transcription custom https://stt.example/openai tok-1 my-model")
    v = load_env_file(sh.vexa_env)
    assert load_env_file(sh.env_file)["COMPOSE_PROFILES"] == "bot"
    assert (v["TRANSCRIPTION_SERVICE_URL"], v["TRANSCRIPTION_SERVICE_TOKEN"],
            v["TRANSCRIPTION_MODEL"]) == ("https://stt.example/openai", "tok-1", "my-model")


def test_transcription_groq_clears_whisper_profile(sh):
    sh("set_transcription local && set_transcription groq gsk_1")
    assert load_env_file(sh.env_file)["COMPOSE_PROFILES"] == "bot,groq"
    assert "WHISPER__MODEL" not in load_env_file(sh.vexa_env)


def test_claude_provider_subscription_removes_api_key(sh):
    sh.env_file.write_text("ANTHROPIC_API_KEY=sk-old\nMEETNOTES_PROVIDER=anthropic\n")
    sh("set_claude_provider subscription")
    assert load_env_file(sh.env_file) == {"MEETNOTES_PROVIDER": "claude-cli"}


def test_claude_provider_api(sh):
    sh("set_claude_provider api")
    assert load_env_file(sh.env_file)["MEETNOTES_PROVIDER"] == "anthropic"


def test_claude_provider_rejects_unknown_choice(sh):
    proc = sh("set_claude_provider other", check=False)
    assert proc.returncode == 1 and "subscription or api" in proc.stderr


def test_bot_signed_in_follows_bot_authenticated(sh):
    assert sh("bot_signed_in", check=False).returncode == 1
    sh('env_set "$VEXA_ENV" BOT_AUTHENTICATED true')
    assert sh("bot_signed_in", check=False).returncode == 0
    sh('env_set "$VEXA_ENV" BOT_AUTHENTICATED false')
    assert sh("bot_signed_in", check=False).returncode == 1


def test_unknown_command_fails(sh):
    proc = sh("main nonsense", check=False)
    assert proc.returncode == 1 and "google-login" in proc.stderr


def fake_docker(tmp_path, script):
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    docker = bin_dir / "docker"
    docker.write_text("#!/bin/sh\n" + script)
    docker.chmod(0o755)
    return bin_dir


def test_check_docker_reports_engine_down(sh, tmp_path):
    bin_dir = fake_docker(tmp_path, 'case "$1" in info) exit 1;; *) exit 0;; esac\n')
    proc = sh("check_docker", path_prepend=bin_dir, check=False)
    assert proc.returncode == 1
    assert "Start Docker" in proc.stderr


def test_check_docker_ok(sh, tmp_path):
    bin_dir = fake_docker(tmp_path, 'case "$1" in info) echo 17179869184;; *) exit 0;; esac\n')
    proc = sh("check_docker", path_prepend=bin_dir)
    assert proc.returncode == 0 and "memory" not in proc.stderr.lower()


def test_check_docker_warns_on_low_memory(sh, tmp_path):
    bin_dir = fake_docker(tmp_path, 'case "$1" in info) echo 4294967296;; *) exit 0;; esac\n')
    proc = sh("check_docker", path_prepend=bin_dir)
    assert proc.returncode == 0 and "memory" in proc.stderr.lower()


# --- --non-interactive (for agents: choices come from the environment or .env) -------------

def test_setting_prefers_environment_over_env_file(sh):
    sh.env_file.write_text("MEETNOTES_TRANSCRIPTION=local\n")
    assert sh("setting MEETNOTES_TRANSCRIPTION").stdout == "local"
    assert sh("MEETNOTES_TRANSCRIPTION=groq setting MEETNOTES_TRANSCRIPTION").stdout == "groq"


def test_noninteractive_transcription_groq_consumes_inputs(sh):
    sh.env_file.write_text("MEETNOTES_TRANSCRIPTION=groq\nGROQ_API_KEY=gsk_9\nMEETNOTES_SINKS=markdown\n")
    sh("NONINTERACTIVE=1 choose_transcription")
    v, e = load_env_file(sh.vexa_env), load_env_file(sh.env_file)
    assert v["TRANSCRIPTION_SERVICE_TOKEN"] == "gsk_9"
    assert e["COMPOSE_PROFILES"] == "bot,groq"
    # The inputs are setup-only (the key is kept in vexa.env, and for recordings as
    # MEETNOTES_TRANSCRIPTION_TOKEN by sync_recording_transcription).
    assert "GROQ_API_KEY" not in e and "MEETNOTES_TRANSCRIPTION" not in e
    assert e["MEETNOTES_SINKS"] == "markdown"


def test_noninteractive_transcription_local_and_custom(sh):
    sh("NONINTERACTIVE=1 MEETNOTES_TRANSCRIPTION=local choose_transcription")
    assert load_env_file(sh.env_file)["COMPOSE_PROFILES"] == "bot,whisper"
    sh("NONINTERACTIVE=1 MEETNOTES_TRANSCRIPTION=custom STT_URL=https://stt.example"
       " STT_MODEL=m1 choose_transcription")
    v = load_env_file(sh.vexa_env)
    assert v["TRANSCRIPTION_SERVICE_URL"] == "https://stt.example"
    assert v["TRANSCRIPTION_MODEL"] == "m1"
    assert "TRANSCRIPTION_SERVICE_TOKEN" not in v


def test_noninteractive_transcription_requires_a_choice_the_first_time(sh):
    proc = sh("NONINTERACTIVE=1 choose_transcription", check=False)
    assert proc.returncode == 1 and "MEETNOTES_TRANSCRIPTION" in proc.stderr
    proc = sh("NONINTERACTIVE=1 MEETNOTES_TRANSCRIPTION=groq choose_transcription", check=False)
    assert proc.returncode == 1 and "GROQ_API_KEY" in proc.stderr


def test_noninteractive_transcription_keeps_the_current_one(sh):
    sh("set_transcription local")
    before = sh.vexa_env.read_bytes()
    sh("NONINTERACTIVE=1 choose_transcription")
    assert sh.vexa_env.read_bytes() == before


def test_noninteractive_claude_defaults_to_subscription(sh):
    sh.env_file.write_text("ANTHROPIC_API_KEY=sk-1\n")
    sh("NONINTERACTIVE=1 choose_claude")
    assert load_env_file(sh.env_file) == {"MEETNOTES_PROVIDER": "claude-cli"}


def test_noninteractive_claude_api_keeps_the_key(sh):
    sh.env_file.write_text("MEETNOTES_PROVIDER=anthropic\nANTHROPIC_API_KEY=sk-1\n")
    sh("NONINTERACTIVE=1 choose_claude")
    assert load_env_file(sh.env_file) == {"MEETNOTES_PROVIDER": "anthropic",
                                          "ANTHROPIC_API_KEY": "sk-1"}


def test_noninteractive_claude_rejects_unknown_provider(sh):
    proc = sh("NONINTERACTIVE=1 MEETNOTES_PROVIDER=gpt choose_claude", check=False)
    assert proc.returncode == 1 and "MEETNOTES_PROVIDER" in proc.stderr


def test_noninteractive_google_login_can_be_skipped(sh):
    proc = sh("google_login() { echo CALLED; }; "
              "NONINTERACTIVE=1 MEETNOTES_GOOGLE_LOGIN=no choose_google_login")
    assert "CALLED" not in proc.stdout and "google-login" in proc.stderr


def test_noninteractive_google_login_runs_when_not_signed_in(sh):
    proc = sh("google_login() { echo CALLED; }; NONINTERACTIVE=1 choose_google_login")
    assert "CALLED" in proc.stdout


def test_noninteractive_google_login_skips_when_signed_in(sh):
    sh('env_set "$VEXA_ENV" BOT_AUTHENTICATED true')
    proc = sh("google_login() { echo CALLED; }; NONINTERACTIVE=1 choose_google_login")
    assert "CALLED" not in proc.stdout
    proc = sh("google_login() { echo CALLED; }; "
              "NONINTERACTIVE=1 MEETNOTES_GOOGLE_LOGIN=yes choose_google_login")
    assert "CALLED" in proc.stdout


def test_main_accepts_non_interactive_flag(sh):
    proc = sh("setup() { echo \"setup NONINTERACTIVE=$NONINTERACTIVE\"; }; "
              "google_login_only() { echo \"login NONINTERACTIVE=$NONINTERACTIVE\"; }; "
              "main --non-interactive && main google-login --non-interactive")
    assert proc.stdout.splitlines() == ["setup NONINTERACTIVE=1", "login NONINTERACTIVE=1"]


def test_recording_transcription_follows_vexa_groq(sh):
    sh("set_mode both && set_transcription groq gsk_123 && sync_recording_transcription")
    e = load_env_file(sh.env_file)
    # the groq-proxy too: Groq's Cloudflare rejects some user agents
    assert e["MEETNOTES_TRANSCRIPTION_URL"] == "http://groq-proxy:8080/openai/v1"
    assert e["MEETNOTES_TRANSCRIPTION_TOKEN"] == "gsk_123"
    assert e["MEETNOTES_TRANSCRIPTION_MODEL"] == "whisper-large-v3-turbo"
    assert len(e["MEETNOTES_INGEST_TOKEN"]) == 64


def test_recording_transcription_follows_local_whisper_and_custom(sh):
    sh("set_mode record && set_transcription groq gsk_1 && sync_recording_transcription"
       " && set_transcription local && sync_recording_transcription")
    e = load_env_file(sh.env_file)
    assert e["MEETNOTES_TRANSCRIPTION_URL"] == "http://whisper:8000/v1"
    assert "MEETNOTES_TRANSCRIPTION_TOKEN" not in e
    assert e["MEETNOTES_TRANSCRIPTION_MODEL"] == "Systran/faster-whisper-small"
    sh("set_transcription custom https://stt.example/ '' '' && sync_recording_transcription")
    e = load_env_file(sh.env_file)
    assert e["MEETNOTES_TRANSCRIPTION_URL"] == "https://stt.example/v1"
    assert e["MEETNOTES_TRANSCRIPTION_MODEL"] == "whisper-1"


def test_recording_transcription_needs_vexa_settings_first(sh):
    sh("set_mode record && sync_recording_transcription")
    assert "MEETNOTES_TRANSCRIPTION_URL" not in load_env_file(sh.env_file)


def test_bot_mode_drops_recording_settings(sh):
    sh("set_mode both && set_transcription groq gsk_1 && sync_recording_transcription"
       " && set_mode bot && sync_recording_transcription")
    e = load_env_file(sh.env_file)
    for key in ("MEETNOTES_INGEST_TOKEN", "MEETNOTES_TRANSCRIPTION_URL",
                "MEETNOTES_TRANSCRIPTION_TOKEN"):
        assert key not in e
    assert load_env_file(sh.vexa_env)["TRANSCRIPTION_SERVICE_TOKEN"] == "gsk_1"  # Vexa's


def test_ingest_token_is_kept_across_runs(sh):
    sh("set_mode record && set_transcription local && sync_recording_transcription")
    first = load_env_file(sh.env_file)["MEETNOTES_INGEST_TOKEN"]
    sh("sync_recording_transcription")
    assert load_env_file(sh.env_file)["MEETNOTES_INGEST_TOKEN"] == first


@pytest.mark.parametrize("mode,transcription,profiles", [
    ("bot", "groq gsk", "bot,groq"),
    ("both", "local", "bot,whisper"),
    ("record", "groq gsk", "groq"),            # no postgres, minio or vexa
    ("record", "local", "whisper"),
    ("record", "custom https://stt.example '' ''", None),
])
def test_profiles_follow_mode_and_transcription(sh, mode, transcription, profiles):
    sh(f"set_mode {mode} && set_transcription {transcription}")
    assert load_env_file(sh.env_file).get("COMPOSE_PROFILES") == profiles


def test_mode_defaults_to_bot_and_rejects_unknown(sh):
    assert sh("current_mode").stdout == "bot"
    sh("NONINTERACTIVE=1 choose_mode")
    assert load_env_file(sh.env_file)["MEETNOTES_MODE"] == "bot"
    sh("NONINTERACTIVE=1 MEETNOTES_MODE=record choose_mode")
    assert load_env_file(sh.env_file)["MEETNOTES_MODE"] == "record"
    sh("NONINTERACTIVE=1 choose_mode")  # kept on the next run
    assert load_env_file(sh.env_file)["MEETNOTES_MODE"] == "record"
    proc = sh("set_mode zoom", check=False)
    assert proc.returncode == 1 and "Unknown mode" in proc.stderr


def test_record_mode_cannot_sign_in_a_bot(sh):
    sh.vexa_env.write_text("POSTGRES_PASSWORD=x\n")
    sh("set_mode record")
    proc = sh("check_docker() { :; }; google_login_only", check=False)
    assert proc.returncode == 1 and "MEETNOTES_MODE=record" in proc.stderr


def test_setup_asks_the_mode_before_anything_else():
    text = SCRIPT.read_text()
    body = text[text.index("setup() {"):]
    assert body.index("choose_mode") < body.index("check_docker") < body.index(
        "choose_transcription")
    assert "docker compose build meetnotes vexa" in body and "uses_bot; then" in body
