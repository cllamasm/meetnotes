#!/usr/bin/env bash
# Install self-hosted Vexa (meeting bot + API) on Ubuntu 24.04 amd64, for use with meetnotes.
#
#   sudo bash scripts/install-vexa.sh
#
# Environment overrides:
#   VEXA_REF   Vexa git tag to install (default below; pinned, not main)
#   VEXA_DIR   install directory (default /opt/vexa)
#   BOT_NAME   name the bot shows in meetings (default "Notetaker (recording)")
#
# Safe to re-run: it reuses the checkout and keeps secrets that were already generated.
set -euo pipefail

VEXA_REF="${VEXA_REF:-v0.13.1}"
VEXA_DIR="${VEXA_DIR:-/opt/vexa}"
VEXA_REPO="https://github.com/Vexa-ai/vexa.git"
BOT_NAME="${BOT_NAME:-Notetaker (recording)}"
GROQ_URL="https://api.groq.com/openai"
GROQ_MODEL="whisper-large-v3-turbo"

info() { printf '\033[1;34m==>\033[0m %s\n' "$*"; }
warn() { printf '\033[1;33mWARN:\033[0m %s\n' "$*" >&2; }
die() { printf '\033[1;31mERROR:\033[0m %s\n' "$*" >&2; exit 1; }

[ "$(id -u)" -eq 0 ] || die "Run as root (sudo bash $0)."

# --- checks -------------------------------------------------------------------
arch="$(uname -m)"
[ "$arch" = "x86_64" ] || die "Vexa's bot image is amd64 only; this machine is $arch."
if [ -r /etc/os-release ]; then
  # shellcheck disable=SC1091
  . /etc/os-release
  if [ "${ID:-}" != "ubuntu" ] || [ "${VERSION_ID:-}" != "24.04" ]; then
    warn "Tested on Ubuntu 24.04; this is ${PRETTY_NAME:-unknown}. Continuing."
  fi
fi

# --- docker -------------------------------------------------------------------
docker_major() { docker version --format '{{.Server.Version}}' 2>/dev/null | cut -d. -f1; }
if ! command -v docker >/dev/null 2>&1; then
  info "Installing Docker (get.docker.com)"
  apt-get update -y
  apt-get install -y ca-certificates curl
  curl -fsSL https://get.docker.com | sh
fi
systemctl enable --now docker >/dev/null 2>&1 || true
major="$(docker_major || true)"
[ -n "$major" ] || die "Docker is installed but the engine is not reachable."
[ "$major" -ge 26 ] || die "Docker engine >= 26 required (found $major). Upgrade Docker and re-run."
command -v git >/dev/null 2>&1 || apt-get install -y git
command -v make >/dev/null 2>&1 || apt-get install -y make
command -v openssl >/dev/null 2>&1 || apt-get install -y openssl

# --- checkout -----------------------------------------------------------------
if [ -d "$VEXA_DIR/.git" ]; then
  info "Updating $VEXA_DIR to $VEXA_REF"
  git -C "$VEXA_DIR" fetch --depth 1 origin "refs/tags/$VEXA_REF:refs/tags/$VEXA_REF"
  git -C "$VEXA_DIR" checkout -q "$VEXA_REF"
else
  info "Cloning Vexa $VEXA_REF into $VEXA_DIR"
  git clone -q --depth 1 --branch "$VEXA_REF" "$VEXA_REPO" "$VEXA_DIR"
fi

COMPOSE_DIR="$VEXA_DIR/deploy/compose"
ENV_FILE="$COMPOSE_DIR/.env"
[ -f "$COMPOSE_DIR/.env.example" ] || die "$COMPOSE_DIR/.env.example not found; is $VEXA_REF supported?"
if [ ! -f "$ENV_FILE" ]; then
  cp "$COMPOSE_DIR/.env.example" "$ENV_FILE"
fi
chmod 600 "$ENV_FILE"

get_env() { grep -E "^$1=" "$ENV_FILE" | head -1 | cut -d= -f2- | sed -E 's/[[:space:]]+#.*$//; s/[[:space:]]+$//'; }
set_env() {
  local key="$1" value="$2" tmp
  tmp="$(mktemp)"
  if grep -qE "^$key=" "$ENV_FILE"; then
    KEY="$key" VALUE="$value" awk 'BEGIN{k=ENVIRON["KEY"]; v=ENVIRON["VALUE"]}
      index($0, k"=")==1 && !done {print k"="v; done=1; next} {print}' "$ENV_FILE" > "$tmp"
  else
    cat "$ENV_FILE" > "$tmp"
    printf '%s=%s\n' "$key" "$value" >> "$tmp"
  fi
  cat "$tmp" > "$ENV_FILE"
  rm -f "$tmp"
}
# Generate a secret unless one was already set (published placeholders count as unset).
ensure_secret() {
  local key="$1" current
  current="$(get_env "$key")"
  case "$current" in
    ""|changeme|dev-*|vexa-secret-key|postgres) set_env "$key" "$(openssl rand -hex 32)" ;;
    *) ;;
  esac
}

info "Generating stack secrets (kept if already set)"
for key in ADMIN_TOKEN INTERNAL_API_SECRET VEXA_SECRETS_KEY VEXA_DISPATCH_SIGNING_KEY \
           VEXA_FLOWS_API_KEY VEXA_FLOWS_ADMIN_KEY VEXA_FLOWS_TIMELINE_KEY; do
  ensure_secret "$key"
done
minio_secret="$(get_env MINIO_SECRET_KEY)"
if [ -z "$minio_secret" ] || [ "$minio_secret" = "vexa-secret-key" ]; then
  minio_secret="$(openssl rand -hex 24)"
  set_env MINIO_ROOT_PASSWORD "$minio_secret"
  set_env MINIO_SECRET_KEY "$minio_secret"
fi
[ -n "$(get_env DEFAULT_BOT_NAME)" ] || set_env DEFAULT_BOT_NAME "$BOT_NAME"

# --- transcription ------------------------------------------------------------
if [ -n "$(get_env TRANSCRIPTION_SERVICE_URL)" ]; then
  info "Transcription already configured ($(get_env TRANSCRIPTION_SERVICE_URL)); keeping it."
else
  cat <<'TXT'

Transcription backend (without one, the bot joins but produces no transcript):
  1) Groq API key  - recommended: fast, cheap, no GPU (https://console.groq.com/keys)
  2) Local Whisper on this CPU - free, slower, uses a few GB of RAM
  3) Hosted Vexa transcription token (https://vexa.ai/account)
TXT
  read -r -p "Choose 1, 2 or 3 [1]: " choice </dev/tty || choice=1
  case "${choice:-1}" in
    1)
      read -r -s -p "Groq API key: " groq_key </dev/tty; echo
      [ -n "$groq_key" ] || die "A Groq API key is required for option 1."
      set_env TRANSCRIPTION_SERVICE_URL "$GROQ_URL"
      set_env TRANSCRIPTION_SERVICE_TOKEN "$groq_key"
      set_env TRANSCRIPTION_MODEL "$GROQ_MODEL"
      ;;
    2)
      tdir="$VEXA_DIR/deploy/transcription"
      [ -f "$tdir/docker-compose.cpu.yml" ] || die "CPU transcription unit not found in $tdir."
      [ -f "$tdir/.env" ] || { [ -f "$tdir/.env.example" ] && cp "$tdir/.env.example" "$tdir/.env"; } || touch "$tdir/.env"
      chmod 600 "$tdir/.env"
      t_token="$(grep -E '^API_TOKEN=' "$tdir/.env" | cut -d= -f2- || true)"
      if [ -z "$t_token" ]; then
        t_token="$(openssl rand -hex 32)"
        grep -v '^API_TOKEN=' "$tdir/.env" > "$tdir/.env.tmp" || true
        printf 'API_TOKEN=%s\nMODEL_SIZE=small\n' "$t_token" >> "$tdir/.env.tmp"
        cat "$tdir/.env.tmp" > "$tdir/.env"; rm -f "$tdir/.env.tmp"
      fi
      info "Starting local Whisper (CPU) on port 8083"
      (cd "$tdir" && docker compose -f docker-compose.cpu.yml up -d)
      # Containers reach the host through the docker0 bridge address.
      bridge_ip="$(ip -4 addr show docker0 2>/dev/null | awk '/inet /{print $2}' | cut -d/ -f1)"
      set_env TRANSCRIPTION_SERVICE_URL "http://${bridge_ip:-172.17.0.1}:8083"
      set_env TRANSCRIPTION_SERVICE_TOKEN "$t_token"
      ;;
    3)
      read -r -p "Hosted transcription URL (from your Vexa account): " h_url </dev/tty
      read -r -s -p "Hosted transcription token: " h_token </dev/tty; echo
      [ -n "$h_url" ] && [ -n "$h_token" ] || die "Both the URL and the token are required."
      set_env TRANSCRIPTION_SERVICE_URL "$h_url"
      set_env TRANSCRIPTION_SERVICE_TOKEN "$h_token"
      ;;
    *) die "Unknown choice '$choice'." ;;
  esac
fi

# --- start --------------------------------------------------------------------
info "Starting Vexa (make all). The first run pulls several images; this takes a while."
cd "$VEXA_DIR"
make all

cat <<TXT

Vexa is running. The API key was printed above by 'make all' (look for the minted key).
  API URL for meetnotes:  http://localhost:18056
  The API listens on 127.0.0.1 only. If meetnotes runs in Docker on this machine, enable
  'network_mode: host' in meetnotes' docker-compose.yml.

Next:  meetnotes setup   (choose "self-hosted", paste the API key)
TXT
