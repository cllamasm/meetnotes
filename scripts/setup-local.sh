#!/usr/bin/env bash
# Set up meetnotes to run entirely on this computer: Vexa Lite (meeting bot + API), optional
# local Whisper, and meetnotes using your Claude subscription. Run it once from the repo:
#
#   bash scripts/setup-local.sh
#
# Afterwards `docker compose up -d` starts everything (see compose.local.yml).
# Safe to re-run: secrets, the Vexa API key, the Claude login and the bot's Google login are kept.
#
# If the bot's Google session ever expires (bots fail to join signed in), sign it in again with:
#
#   bash scripts/setup-local.sh google-login
#
# It first asks what meetnotes is for (MEETNOTES_MODE): `bot` (meetings the Vexa bot joins),
# `record` (calls recorded on this computer with `meetnotes record`: no Vexa, no Google
# account, only the meetnotes container and the transcription) or `both`.
#
# For agents and scripts, --non-interactive asks nothing: choices come from environment
# variables or from .env (MEETNOTES_MODE=bot|record|both, default bot;
# MEETNOTES_TRANSCRIPTION=groq|local|custom with GROQ_API_KEY,
# WHISPER_MODEL or STT_URL/STT_TOKEN/STT_MODEL; MEETNOTES_PROVIDER; MEETNOTES_GOOGLE_LOGIN=no
# to skip the Google sign-in; and everything `meetnotes setup --non-interactive` reads).
# See skills/install-meetnotes/SKILL.md.
#
# Writes (both 0600, git-ignored):
#   vexa.env  secrets and transcription settings for the Vexa containers
#   .env      meetnotes settings, plus COMPOSE_FILE/COMPOSE_PROFILES for docker compose, the
#             token of the recording endpoint (MEETNOTES_INGEST_TOKEN) and a copy of the
#             transcription settings, which `meetnotes record` recordings use too
set -euo pipefail

ENV_FILE="${ENV_FILE:-.env}"
NONINTERACTIVE="${NONINTERACTIVE:-}"
VEXA_ENV="${VEXA_ENV:-vexa.env}"

# Groq through the groq-proxy service (compose.local.yml): Groq's Cloudflare rejects the
# Python user agent of Vexa's transcription check.
GROQ_URL="http://groq-proxy:8080/openai"
GROQ_MODEL="whisper-large-v3-turbo"
LOCAL_WHISPER_MODEL="Systran/faster-whisper-small"
VEXA_USER_EMAIL="meetnotes@localhost"
GATEWAY_URL="http://127.0.0.1:18056"
BOT_SCREEN_URL="http://localhost:16080/vnc.html?autoconnect=1&resize=scale"
BOT_S3_USER="meetnotes-bot"
BOT_POLICY="meetnotes-bot-userdata"
LOGIN_PROFILE_DIR="/tmp/meetnotes-google-login"
PROVISION_CLI="/app/core/meetings/modules/remote-browser/dist/provision-cli.js"
MIN_MEMORY_BYTES=$((6 * 1024 * 1024 * 1024))

info() { printf '\033[1;34m==>\033[0m %s\n' "$*"; }
warn() { printf '\033[1;33mWARN:\033[0m %s\n' "$*" >&2; }
die() { printf '\033[1;31mERROR:\033[0m %s\n' "$*" >&2; exit 1; }

# --- .env helpers -------------------------------------------------------------------------

# Print the value of KEY in FILE (empty if missing), without surrounding quotes.
env_get() {
  local file="$1" key="$2" line
  [ -f "$file" ] || return 0
  line="$(grep -E "^${key}=" "$file" | tail -n 1 || true)"
  line="${line#*=}"
  case "$line" in
    \"*\") line="${line#\"}"; line="${line%\"}" ;;
    \'*\') line="${line#\'}"; line="${line%\'}" ;;
  esac
  printf '%s' "$line"
}

# Add or replace KEY=VALUE in FILE, keeping the file readable only by its owner.
env_set() {
  local file="$1" key="$2" value="$3" tmp
  tmp="$(umask 077; mktemp "${file}.XXXXXX")"
  if [ -f "$file" ]; then grep -vE "^${key}=" "$file" > "$tmp" || true; fi
  printf '%s=%s\n' "$key" "$value" >> "$tmp"
  chmod 600 "$tmp"
  mv "$tmp" "$file"
}

env_unset() {
  local file="$1" key="$2" tmp
  [ -f "$file" ] || return 0
  tmp="$(umask 077; mktemp "${file}.XXXXXX")"
  grep -vE "^${key}=" "$file" > "$tmp" || true
  chmod 600 "$tmp"
  mv "$tmp" "$file"
}

# A setup choice: the environment variable KEY, else KEY in .env.
setting() {
  local key="$1"
  if [ -n "${!key:-}" ]; then printf '%s' "${!key}"; else env_get "$ENV_FILE" "$key"; fi
}

# Remove --non-interactive inputs from .env once used (the Groq key then lives only in vexa.env).
forget_inputs() {
  local key
  for key in "$@"; do env_unset "$ENV_FILE" "$key"; done
}

random_hex() { od -An -N32 -tx1 /dev/urandom | tr -d ' \n'; }

# Set KEY to a random 64-hex secret only if it has no value yet.
ensure_secret() {
  local file="$1" key="$2"
  [ -n "$(env_get "$file" "$key")" ] || env_set "$file" "$key" "$(random_hex)"
}

# Copy KEY's value to ALIAS if they differ (the containers read different names).
mirror() {
  local file="$1" key="$2" alias="$3" value
  value="$(env_get "$file" "$key")"
  [ "$(env_get "$file" "$alias")" = "$value" ] || env_set "$file" "$alias" "$value"
}

# Every secret the Vexa containers need, generated once and then kept.
write_vexa_secrets() {
  local key user password
  for key in POSTGRES_PASSWORD ADMIN_API_TOKEN INTERNAL_API_SECRET VEXA_DISPATCH_SIGNING_KEY \
             MINIO_ROOT_PASSWORD BOT_S3_SECRET_KEY; do
    ensure_secret "$VEXA_ENV" "$key"
  done
  [ -n "$(env_get "$VEXA_ENV" MINIO_ROOT_USER)" ] || env_set "$VEXA_ENV" MINIO_ROOT_USER vexa
  # The bot's Google session is stored with this MinIO user, limited to userdata/ (the
  # credentials travel into every bot process, so they must not be the root ones).
  [ "$(env_get "$VEXA_ENV" BOT_S3_ACCESS_KEY)" = "$BOT_S3_USER" ] \
    || env_set "$VEXA_ENV" BOT_S3_ACCESS_KEY "$BOT_S3_USER"
  mirror "$VEXA_ENV" POSTGRES_PASSWORD DB_PASSWORD
  mirror "$VEXA_ENV" ADMIN_API_TOKEN ADMIN_TOKEN
  mirror "$VEXA_ENV" MINIO_ROOT_USER MINIO_ACCESS_KEY
  mirror "$VEXA_ENV" MINIO_ROOT_PASSWORD MINIO_SECRET_KEY
  user="$(env_get "$VEXA_ENV" MINIO_ROOT_USER)"
  password="$(env_get "$VEXA_ENV" MINIO_ROOT_PASSWORD)"
  local mc_host="http://${user}:${password}@minio:9000"
  [ "$(env_get "$VEXA_ENV" MC_HOST_local)" = "$mc_host" ] || env_set "$VEXA_ENV" MC_HOST_local "$mc_host"
}

# set_transcription groq KEY | local [MODEL] | custom URL TOKEN MODEL
set_transcription() {
  local choice="$1"
  case "$choice" in
    groq)
      env_set "$VEXA_ENV" TRANSCRIPTION_SERVICE_URL "$GROQ_URL"
      env_set "$VEXA_ENV" TRANSCRIPTION_SERVICE_TOKEN "$2"
      env_set "$VEXA_ENV" TRANSCRIPTION_MODEL "$GROQ_MODEL"
      env_unset "$VEXA_ENV" WHISPER__MODEL
      ;;
    local)
      env_set "$VEXA_ENV" TRANSCRIPTION_SERVICE_URL "http://whisper:8000"
      env_unset "$VEXA_ENV" TRANSCRIPTION_SERVICE_TOKEN
      env_unset "$VEXA_ENV" TRANSCRIPTION_MODEL  # Vexa then sends whisper-1, served as WHISPER__MODEL
      env_set "$VEXA_ENV" WHISPER__MODEL "${2:-$LOCAL_WHISPER_MODEL}"
      ;;
    custom)
      env_set "$VEXA_ENV" TRANSCRIPTION_SERVICE_URL "$2"
      if [ -n "$3" ]; then env_set "$VEXA_ENV" TRANSCRIPTION_SERVICE_TOKEN "$3"
      else env_unset "$VEXA_ENV" TRANSCRIPTION_SERVICE_TOKEN; fi
      if [ -n "$4" ]; then env_set "$VEXA_ENV" TRANSCRIPTION_MODEL "$4"
      else env_unset "$VEXA_ENV" TRANSCRIPTION_MODEL; fi
      env_unset "$VEXA_ENV" WHISPER__MODEL
      ;;
    *) die "Unknown transcription choice '$choice' (groq, local or custom)." ;;
  esac
  write_profiles
}

# The mode: bot, record or both (bot when not chosen yet, as before the modes existed).
current_mode() {
  local mode
  mode="$(env_get "$ENV_FILE" MEETNOTES_MODE)"
  printf '%s' "${mode:-bot}"
}

uses_bot() { [ "$(current_mode)" != record ]; }
uses_record() { [ "$(current_mode)" != bot ]; }

# The compose service that transcribes (groq-proxy or whisper), if it runs in this stack.
transcription_service() {
  case "$(env_get "$VEXA_ENV" TRANSCRIPTION_SERVICE_URL)" in
    http://groq-proxy:*) printf groq-proxy ;;
    http://whisper:*) printf whisper ;;
  esac
}

# COMPOSE_PROFILES from the mode and the transcription: `bot` runs postgres, minio and vexa.
write_profiles() {
  local profiles=""
  uses_bot && profiles="bot"
  case "$(transcription_service)" in
    groq-proxy) profiles="${profiles:+$profiles,}groq" ;;
    whisper) profiles="${profiles:+$profiles,}whisper" ;;
  esac
  if [ -n "$profiles" ]; then env_set "$ENV_FILE" COMPOSE_PROFILES "$profiles"
  else env_unset "$ENV_FILE" COMPOSE_PROFILES; fi
}

set_mode() {
  case "$1" in
    bot|record|both) env_set "$ENV_FILE" MEETNOTES_MODE "$1" ;;
    *) die "Unknown mode '$1' (bot, record or both)." ;;
  esac
  write_profiles
}

# The meetnotes container transcribes `meetnotes record` recordings itself, with the same
# service as Vexa. It reads only .env, so the settings are copied there from vexa.env
# (as the OpenAI-style base URL, ending in /v1). Run on every setup, so older installs get them.
sync_recording_transcription() {
  local url token model key
  if ! uses_record; then
    for key in MEETNOTES_INGEST_TOKEN MEETNOTES_TRANSCRIPTION_URL MEETNOTES_TRANSCRIPTION_TOKEN \
               MEETNOTES_TRANSCRIPTION_MODEL; do
      env_unset "$ENV_FILE" "$key"
    done
    return 0
  fi
  # The token `meetnotes record` uses to send audio to the meetnotes container.
  ensure_secret "$ENV_FILE" MEETNOTES_INGEST_TOKEN
  url="$(env_get "$VEXA_ENV" TRANSCRIPTION_SERVICE_URL)"
  [ -n "$url" ] || return 0
  env_set "$ENV_FILE" MEETNOTES_TRANSCRIPTION_URL "${url%/}/v1"
  token="$(env_get "$VEXA_ENV" TRANSCRIPTION_SERVICE_TOKEN)"
  if [ -n "$token" ]; then env_set "$ENV_FILE" MEETNOTES_TRANSCRIPTION_TOKEN "$token"
  else env_unset "$ENV_FILE" MEETNOTES_TRANSCRIPTION_TOKEN; fi
  # Local Whisper serves the model it was started with; Vexa sends whisper-1 for it.
  model="$(env_get "$VEXA_ENV" TRANSCRIPTION_MODEL)"
  [ -n "$model" ] || model="$(env_get "$VEXA_ENV" WHISPER__MODEL)"
  env_set "$ENV_FILE" MEETNOTES_TRANSCRIPTION_MODEL "${model:-whisper-1}"
}

# set_claude_provider subscription | api
# The API key itself is asked (and validated) later by `meetnotes setup --local`. With the
# subscription, a leftover ANTHROPIC_API_KEY is removed: Claude Code would use it instead of
# the login and bill the API.
set_claude_provider() {
  case "$1" in
    subscription)
      env_set "$ENV_FILE" MEETNOTES_PROVIDER claude-cli
      env_unset "$ENV_FILE" ANTHROPIC_API_KEY
      ;;
    api) env_set "$ENV_FILE" MEETNOTES_PROVIDER anthropic ;;
    *) die "Unknown Claude choice '$1' (subscription or api)." ;;
  esac
}

# True once the bot has a stored Google session (bots then join signed in).
bot_signed_in() { [ "$(env_get "$VEXA_ENV" BOT_AUTHENTICATED)" = true ]; }

check_docker() {
  command -v docker >/dev/null 2>&1 \
    || die "Docker is not installed. Install Docker Desktop (macOS) or Docker Engine (Linux)."
  docker info >/dev/null 2>&1 \
    || die "Docker is not running. Start Docker (Docker Desktop) and run this again."
  docker compose version >/dev/null 2>&1 \
    || die "Docker Compose v2 is required (the 'docker compose' command)."
  local memory
  memory="$(docker info --format '{{.MemTotal}}' 2>/dev/null || echo 0)"
  case "$memory" in ''|*[!0-9]*) memory=0 ;; esac
  if uses_bot && [ "$memory" -gt 0 ] && [ "$memory" -lt "$MIN_MEMORY_BYTES" ]; then
    warn "Docker has $((memory / 1024 / 1024 / 1024)) GB of memory; 6 GB or more is recommended" \
         "(Docker Desktop > Settings > Resources)."
  fi
}

# --- interactive steps ----------------------------------------------------------------------

ask() {  # ask VAR "prompt" [default]
  local __var="$1" prompt="$2" default="${3:-}" answer
  if [ -n "$default" ]; then prompt="$prompt [$default]"; fi
  read -r -p "$prompt: " answer </dev/tty || answer=""
  printf -v "$__var" '%s' "${answer:-$default}"
}

ask_secret() {  # ask_secret VAR "prompt"
  local __var="$1" prompt="$2" answer
  read -r -s -p "$prompt: " answer </dev/tty || answer=""
  echo
  printf -v "$__var" '%s' "$answer"
}

choose_mode() {
  local current choice
  if [ -n "$NONINTERACTIVE" ]; then
    choice="$(setting MEETNOTES_MODE)"
    set_mode "${choice:-$(current_mode)}"
    return 0
  fi
  current="$(env_get "$ENV_FILE" MEETNOTES_MODE)"
  if [ -n "$current" ]; then
    ask choice "meetnotes is set up for: $current. Change it? (y/N)"
    case "$choice" in y|Y|yes|s|S|si|sí) ;; *) set_mode "$current"; return 0 ;; esac
  fi
  cat <<'TXT'

What should meetnotes take notes of?
  1) Meetings a bot joins: invite the bot's email to a Google Meet, Zoom or Teams meeting.
     Runs Vexa (the bot) here and needs a Google account for the bot; 6 GB of memory.
  2) Calls you record on this computer with `meetnotes record` (microphone and system
     audio, for Slack, WhatsApp, in person...). No bot, no Vexa, no Google account.
  3) Both, as you choose for each meeting.
TXT
  ask choice "Choose 1, 2 or 3" "1"
  case "$choice" in
    1) set_mode bot ;;
    2) set_mode record ;;
    3) set_mode both ;;
    *) die "Unknown choice '$choice'." ;;
  esac
}

choose_transcription() {
  local current choice key url token model
  current="$(env_get "$VEXA_ENV" TRANSCRIPTION_SERVICE_URL)"
  if [ -n "$NONINTERACTIVE" ]; then
    choice="$(setting MEETNOTES_TRANSCRIPTION)"
    if [ -z "$choice" ]; then
      [ -n "$current" ] && return 0
      die "Set MEETNOTES_TRANSCRIPTION to groq, local or custom."
    fi
    case "$choice" in
      groq)
        key="$(setting GROQ_API_KEY)"
        [ -n "$key" ] || die "MEETNOTES_TRANSCRIPTION=groq needs GROQ_API_KEY."
        set_transcription groq "$key"
        ;;
      local) set_transcription local "$(setting WHISPER_MODEL)" ;;
      custom)
        url="$(setting STT_URL)"
        [ -n "$url" ] || die "MEETNOTES_TRANSCRIPTION=custom needs STT_URL."
        set_transcription custom "$url" "$(setting STT_TOKEN)" "$(setting STT_MODEL)"
        ;;
      *) die "Unknown MEETNOTES_TRANSCRIPTION '$choice' (groq, local or custom)." ;;
    esac
    forget_inputs MEETNOTES_TRANSCRIPTION GROQ_API_KEY WHISPER_MODEL STT_URL STT_TOKEN STT_MODEL
    return 0
  fi
  if [ -n "$current" ]; then
    ask choice "Transcription is set to $current. Change it? (y/N)"
    case "$choice" in y|Y|yes|s|S|si|sí) ;; *) return 0 ;; esac
  fi
  cat <<'TXT'

How should meetings and recordings be transcribed?
  1) Groq API (free tier or paid, ~$0.04 per hour of audio): https://console.groq.com/keys
  2) Whisper on this computer: free, no account, uses CPU during meetings
  3) Your own speech-to-text server (OpenAI-compatible URL)
TXT
  ask choice "Choose 1, 2 or 3" "1"
  case "$choice" in
    1)
      ask_secret key "Groq API key"
      [ -n "$key" ] || die "A Groq API key is required for option 1."
      set_transcription groq "$key"
      ;;
    2)
      ask model "Whisper model" "$LOCAL_WHISPER_MODEL"
      set_transcription local "$model"
      ;;
    3)
      ask url "Server URL (the part before /v1/audio/transcriptions)"
      [ -n "$url" ] || die "A URL is required for option 3."
      ask_secret token "Token (empty if none)"
      ask model "Model name (empty for whisper-1)"
      set_transcription custom "$url" "$token" "$model"
      ;;
    *) die "Unknown choice '$choice'." ;;
  esac
}

choose_claude() {
  local current choice
  if [ -n "$NONINTERACTIVE" ]; then
    case "$(setting MEETNOTES_PROVIDER)" in
      ""|claude-cli) set_claude_provider subscription ;;
      anthropic)
        set_claude_provider api
        # From the environment too, since the meetnotes container reads only .env.
        [ -z "${ANTHROPIC_API_KEY:-}" ] || env_set "$ENV_FILE" ANTHROPIC_API_KEY "$ANTHROPIC_API_KEY"
        ;;
      *) die "Unknown MEETNOTES_PROVIDER '$(setting MEETNOTES_PROVIDER)' (claude-cli or anthropic)." ;;
    esac
    return 0
  fi
  current="$(env_get "$ENV_FILE" MEETNOTES_PROVIDER)"
  if [ -n "$current" ]; then
    case "$current" in
      anthropic) current="an Anthropic API key" ;;
      *) current="your Claude subscription" ;;
    esac
    ask choice "Claude is set to use $current. Change it? (y/N)"
    case "$choice" in y|Y|yes|s|S|si|sí) ;; *) return 0 ;; esac
  fi
  cat <<'TXT'

How should meetnotes use Claude to write the notes?
  1) Your Claude subscription (Pro or Max): no extra cost, uses your plan's usage limits;
     you log in once inside the container
  2) An Anthropic API key: pay per use (https://console.anthropic.com); asked in a moment
TXT
  ask choice "Choose 1 or 2" "1"
  case "$choice" in
    1) set_claude_provider subscription ;;
    2) set_claude_provider api ;;
    *) die "Unknown choice '$choice'." ;;
  esac
}

wait_for_gateway() {
  info "Waiting for Vexa to start (the first time can take a few minutes)..."
  local i
  for i in $(seq 1 60); do
    if curl -sf -o /dev/null "$GATEWAY_URL/health"; then
      info "Vexa is up at $GATEWAY_URL"
      return 0
    fi
    sleep 5
  done
  die "Vexa did not start in 5 minutes. See: docker compose logs vexa"
}

create_bucket() {
  local i
  for i in $(seq 1 30); do
    if docker compose run --rm --no-deps minio-init >/dev/null 2>&1; then return 0; fi
    sleep 2
  done
  die "Could not create the storage bucket. See: docker compose logs minio"
}

# Create (or reuse) the Vexa user and mint an API key, from inside the Vexa container.
mint_vexa_key() {
  docker compose exec -T -e MEETNOTES_EMAIL="$VEXA_USER_EMAIL" vexa python3 - <<'PY'
import json, os, urllib.error, urllib.request

BASE = "http://localhost:8001"
HEADERS = {"X-Admin-API-Key": os.environ["ADMIN_API_TOKEN"], "Content-Type": "application/json"}
EMAIL = os.environ["MEETNOTES_EMAIL"]


def call(method, path, body=None):
    data = json.dumps(body).encode() if body is not None else None
    req = urllib.request.Request(BASE + path, data=data, method=method, headers=HEADERS)
    with urllib.request.urlopen(req, timeout=30) as resp:
        return json.load(resp)


try:
    user = call("GET", f"/admin/users/email/{EMAIL}")
except urllib.error.HTTPError as exc:
    if exc.code != 404:
        raise
    user = call("POST", "/admin/users", {"email": EMAIL, "name": "meetnotes"})
token = call("POST", f"/admin/users/{user['id']}/tokens",
             {"scopes": ["bot", "tx"], "name": "meetnotes"})
print(token["token"])
PY
}

# The MinIO user that stores the bot's Google session (idempotent).
create_bot_storage_user() {
  local password
  password="$(env_get "$VEXA_ENV" BOT_S3_SECRET_KEY)"
  docker compose run --rm --no-deps minio-init admin user add local "$BOT_S3_USER" "$password" \
    >/dev/null || die "Could not create the bot's storage user. See: docker compose logs minio"
  docker compose run --rm --no-deps minio-init \
    admin policy create local "$BOT_POLICY" /policies/bot-userdata.json >/dev/null \
    || die "Could not create the bot's storage policy. See: docker compose logs minio"
  # Fails when the policy is already attached, which is fine.
  docker compose run --rm --no-deps minio-init \
    admin policy attach local "$BOT_POLICY" --user "$BOT_S3_USER" >/dev/null 2>&1 || true
}

# Sign the bot in to its own Google account in the Vexa container's browser, and keep the
# session so every bot joins signed in. Google Meet refuses anonymous bots.
google_login() {
  create_bot_storage_user
  cat <<TXT

Sign the bot in to its Google account (the account only for the bot, not yours).
  1. Open this in your browser: $BOT_SCREEN_URL
     You will see the bot's screen with a Google sign-in page.
  2. Sign in there with the bot's account (email, password and any verification).
  3. When Google shows the account is signed in, this step finishes by itself (15 min max).
TXT
  [ -n "$NONINTERACTIVE" ] || read -r -p "Press Enter when the page is open..." _ </dev/tty || true
  local status=0
  docker compose exec -T -e DISPLAY=:99 -e LOGIN_PROFILE_DIR="$LOGIN_PROFILE_DIR" \
    -e LOGIN_TIMEOUT_MS=900000 vexa node "$PROVISION_CLI" google || status=$?
  # The local copy holds the account's cookies; the kept one is in MinIO.
  docker compose exec -T vexa rm -rf "$LOGIN_PROFILE_DIR" || true
  [ "$status" -eq 0 ] || die "The bot was not signed in. Run: bash scripts/setup-local.sh google-login"
  env_set "$VEXA_ENV" BOT_AUTHENTICATED true
  info "The bot is signed in to Google. Restarting Vexa so bots use the account..."
  docker compose up -d --no-deps --force-recreate vexa
  wait_for_gateway
}

choose_google_login() {
  local choice
  if [ -n "$NONINTERACTIVE" ]; then
    case "$(setting MEETNOTES_GOOGLE_LOGIN)" in
      no) warn "Skipping the Google sign-in; Google Meet may refuse the bot." \
               "Sign it in later with: bash scripts/setup-local.sh google-login" ;;
      yes) google_login ;;
      *) bot_signed_in || google_login ;;
    esac
    forget_inputs MEETNOTES_GOOGLE_LOGIN
    return 0
  fi
  if bot_signed_in; then
    ask choice "The bot is signed in to Google. Sign it in again? (y/N)"
    case "$choice" in y|Y|yes|s|S|si|sí) google_login ;; esac
    return 0
  fi
  cat <<'TXT'

Google Meet refuses bots that join without a Google account. Sign the bot in to a Google
account created only for it (never your own): it joins as that account.
TXT
  ask choice "Sign the bot in now? (Y/n)" "y"
  case "$choice" in
    n|N|no) warn "The bot joins anonymously; Google Meet may refuse it." \
                 "Sign it in later with: bash scripts/setup-local.sh google-login" ;;
    *) google_login ;;
  esac
}

claude_answers() {
  docker compose run --rm --no-deps --entrypoint claude meetnotes \
    -p "Reply with OK" --output-format json >/dev/null 2>&1
}

ensure_claude_login() {
  if claude_answers; then
    info "Claude Code is already logged in inside the meetnotes container."
    return 0
  fi
  # The login needs a person at a terminal (/login opens a browser and asks for a code).
  [ -z "$NONINTERACTIVE" ] || die "Claude Code is not logged in. In a terminal, from this folder, run:
  docker compose run --rm -it --no-deps --entrypoint claude meetnotes
type /login, follow the link, paste the code, then /exit. Then run this script again."
  cat <<'TXT'

Log in to Claude with your subscription (once; the login is kept in a Docker volume).
Claude Code opens next: type /login, follow the link in your browser, paste the code back,
and when it says you are logged in, type /exit.
TXT
  read -r -p "Press Enter to continue..." _ </dev/tty || true
  docker compose run --rm -it --no-deps --entrypoint claude meetnotes || true
  claude_answers || die "Claude still does not answer. Run this script again to retry the login."
  info "Claude Code is logged in."
}

main() {
  local command="" arg
  for arg in "$@"; do
    case "$arg" in
      --non-interactive) NONINTERACTIVE=1 ;;
      *) [ -z "$command" ] || die "Unexpected argument '$arg'."; command="$arg" ;;
    esac
  done
  case "$command" in
    "") setup ;;
    google-login) google_login_only ;;
    *) die "Unknown command '$command'. Run with no arguments, or with google-login." ;;
  esac
}

# Re-sign the bot in to Google (when its session expired), with the stack already set up.
google_login_only() {
  cd "$(dirname "$0")/.."
  check_docker
  [ -s "$VEXA_ENV" ] || die "Run bash scripts/setup-local.sh first."
  uses_bot || die "meetnotes is set up without the bot (MEETNOTES_MODE=record); run" \
    "bash scripts/setup-local.sh and choose the bot to use it."
  write_vexa_secrets
  docker compose build vexa
  docker compose up -d postgres minio vexa
  wait_for_gateway
  google_login
}

setup() {
  cd "$(dirname "$0")/.."
  info "meetnotes: everything on this computer"
  command -v docker >/dev/null 2>&1 \
    || die "Docker is not installed. Install Docker Desktop (macOS) or Docker Engine (Linux)."

  for f in "$ENV_FILE" "$VEXA_ENV"; do
    [ -f "$f" ] || (umask 077; : > "$f")
    chmod 600 "$f"
  done
  env_set "$ENV_FILE" COMPOSE_FILE compose.local.yml
  mkdir -p data

  choose_mode
  check_docker
  choose_transcription
  sync_recording_transcription
  choose_claude

  if uses_bot; then
    write_vexa_secrets
    info "Building the images (meetnotes with Claude Code, Vexa with the aws CLI) and starting Vexa..."
    docker compose build meetnotes vexa
    docker compose up -d postgres minio
    create_bucket
    docker compose up -d vexa $(transcription_service)
    wait_for_gateway
  else
    info "Building the meetnotes image (with Claude Code)..."
    docker compose build meetnotes
    # Switching from the bot to recording only: stop the bot's containers (data is kept).
    docker compose --profile bot stop vexa minio postgres >/dev/null 2>&1 || true
  fi

  # The meetnotes container runs as uid 1000; let it write ./data whatever the host uid is.
  docker compose run --rm --no-deps --user 0 --entrypoint chown meetnotes -R 1000:1000 /data

  if uses_bot; then
    if [ -z "$(env_get "$ENV_FILE" VEXA_API_KEY)" ]; then
      info "Creating the Vexa API key for meetnotes..."
      local key
      key="$(mint_vexa_key | tail -n 1)"
      [ -n "$key" ] || die "Could not create the Vexa API key. See: docker compose logs vexa"
      env_set "$ENV_FILE" VEXA_API_KEY "$key"
    else
      info "Reusing the Vexa API key in $ENV_FILE."
    fi
    choose_google_login
  fi

  if [ "$(env_get "$ENV_FILE" MEETNOTES_PROVIDER)" = anthropic ]; then
    info "Claude: Anthropic API key (asked and checked in the next step)."
  else
    ensure_claude_login
  fi

  if uses_bot; then info "meetnotes setup: the bot's calendar and where the notes go"
  else info "meetnotes setup: where the notes go"; fi
  if [ -n "$NONINTERACTIVE" ]; then
    # Values come from .env, plus these if they are set in this environment.
    docker compose run --rm --no-deps --user "$(id -u):$(id -g)" \
      -e MEETNOTES_ICS_URL -e MEETNOTES_BOT_NAME -e MEETNOTES_SINKS -e NOTION_TOKEN \
      -e NOTION_DATABASE_ID -e NOTION_PARENT_PAGE_ID -e MEETNOTES_MODEL meetnotes \
      setup --local --non-interactive --env-file /config/.env
  else
    docker compose run --rm -it --no-deps --user "$(id -u):$(id -g)" meetnotes \
      setup --local --env-file /config/.env
  fi

  info "Checking everything..."
  # Like the worker: settings come from the environment docker compose builds from .env.
  # (/config/.env may be readable only by the host user, e.g. root, not by uid 1000.)
  docker compose run --rm --no-deps meetnotes doctor || true

  cat <<'TXT'

Done. Start everything with:

  docker compose up -d

Then:
  docker compose logs -f meetnotes      what the worker is doing
  docker compose exec meetnotes meetnotes status
TXT
  if uses_record; then
    cat <<'TXT'

To take notes of a call, record it from this computer (from this folder):
  pipx install '.[record]'      once; then check with: meetnotes doctor --record
  meetnotes record              when the call starts; Ctrl+C when it ends
No bot joins: tell the other participants you are recording.
TXT
  fi
  if uses_bot; then
    cat <<'TXT'

The bot joins meetings from this computer: it must be on and awake at meeting time.
TXT
  fi
  cat <<'TXT'
On macOS, enable Docker Desktop > Settings > General > "Start Docker Desktop when you sign in"
so everything comes back after a restart.
TXT
}

if [ "${BASH_SOURCE[0]}" = "$0" ]; then
  main "$@"
fi
