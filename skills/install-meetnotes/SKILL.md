---
name: install-meetnotes
description: Install, configure and start meetnotes (the meeting bot that writes meeting notes to Notion or Markdown). Use this skill when the user asks to install, set up, launch or reinstall meetnotes.
disable-model-invocation: true
---

# Install meetnotes

meetnotes sends a bot ([Vexa](https://github.com/Vexa-ai/vexa)) to the meetings its Google
account is invited to, then has Claude write the notes and publishes them to Notion and/or
Markdown files. You run the commands; a few steps need the user (Google and Claude sign-ins in
a browser). Tell them when it is their turn, wait for them, and then continue.

## Rules

- **Secrets** (API keys, the iCal address, the Notion token): write them only into `.env`
  (mode 600, git-ignored) with the `env_set` helper from Step 3. Never print `.env` or
  `vexa.env`, never repeat a key back, and never commit them.
- Every setup command can be run again safely: it keeps secrets, keys and logins.
- If a step fails, show the user the error, fix the cause and run the step again. Do not
  edit the Vexa patches in `docker/`.

## Step 1: Ask the user

Ask all of this in one go, before you run anything:

1. **Where it runs:**
   - **On this computer** (recommended): bot, transcription and meetnotes in Docker. Needs
     Docker Desktop or Docker Engine and about 16 GB of RAM, and the computer must be on and
     awake at meeting time. Only macOS and Linux.
   - **Hosted Vexa**: the bot runs on vexa.ai (needs a Vexa API key from <https://vexa.ai>);
     only meetnotes runs here.
2. **Transcription** (on this computer only): **Groq** (free tier, API key from
   <https://console.groq.com/keys>), **Whisper on this computer** (free, uses CPU), or **their
   own OpenAI-compatible speech-to-text server** (URL, optional token and model).
3. **Claude:** **their Claude subscription** (Pro or Max; they will log in once) or **an
   Anthropic API key** (pay per use, <https://console.anthropic.com>).
4. **Where the notes go:** Markdown files, Notion, or both. For Notion: an integration token
   from <https://www.notion.so/my-integrations>, and the link to a Notion table (or to the page
   that holds it), or to a page where meetnotes creates a new *Meeting Notes* database. The
   table or page must be shared with the integration (in Notion: ••• > Connections).
5. **The bot's Google account and calendar** (the user does this, about 5 minutes): a new
   Google account only for the bot, never their own. Point them to
   [docs/google-calendar.md](https://github.com/cllamasm/meetnotes/blob/main/docs/google-calendar.md):
   set *Add invitations to my calendar* to **From everyone**, then copy the calendar's
   **Secret address in iCal format** (ends in `basic.ics`). They may skip it for now; then
   the bot joins no meetings until they run setup again with it.

## Step 2: Get the code

Ask the user where to keep meetnotes (default `~/meetnotes`). This folder stays: the stack
runs from it and stores its data in it, so do not use a temporary folder.

```bash
git clone https://github.com/cllamasm/meetnotes.git ~/meetnotes
cd ~/meetnotes
```

If the folder already holds a clone, run `git pull` there instead.

## Step 3: Write the answers into `.env`

Use the script's helper, which keeps `.env` readable only by the user:

```bash
set_env() { bash -c 'source scripts/setup-local.sh && env_set "${ENV_FILE:-.env}" "$1" "$2"' _ "$1" "$2"; }
```

Set only what applies:

| Answer | Lines |
|---|---|
| Groq | `MEETNOTES_TRANSCRIPTION=groq`, `GROQ_API_KEY=…` |
| Whisper on this computer | `MEETNOTES_TRANSCRIPTION=local` |
| Own server | `MEETNOTES_TRANSCRIPTION=custom`, `STT_URL=…` (the part before `/v1/audio/transcriptions`), optional `STT_TOKEN`, `STT_MODEL` |
| Claude subscription | `MEETNOTES_PROVIDER=claude-cli` |
| Anthropic API key | `MEETNOTES_PROVIDER=anthropic`, `ANTHROPIC_API_KEY=…` |
| Hosted Vexa | `VEXA_API_KEY=…` |
| Bot calendar | `MEETNOTES_ICS_URL=…` |
| Markdown / Notion / both | `MEETNOTES_SINKS=markdown`, `notion` or `notion,markdown` |
| Notion | `NOTION_TOKEN=…`, and `NOTION_DATABASE_ID=<table link>` or `NOTION_PARENT_PAGE_ID=<page link>` |

For example: `set_env MEETNOTES_SINKS markdown`. Links can be pasted as they are.

Then follow **Step 4A** (on this computer) or **Step 4B** (hosted Vexa).

## Step 4A: Everything on this computer

1. **Check Docker:** `docker info` and `docker compose version` must work. If not, ask the
   user to install or start Docker Desktop (macOS) or Docker Engine (Linux) and wait.

2. **Run the setup** in the background: the first run builds images and can take 10 minutes
   or more.

   ```bash
   MEETNOTES_GOOGLE_LOGIN=no bash scripts/setup-local.sh --non-interactive
   ```

   It builds and starts Vexa, creates the Vexa API key, registers the bot calendar, sets up
   the outputs and runs `meetnotes doctor`. The Google sign-in is left for step 4.

3. **Claude subscription only.** If the setup stops with *Claude Code is not logged in*, the
   user must log in at a terminal (you cannot: it is interactive). Ask them to run, in a
   terminal in the meetnotes folder:

   ```bash
   docker compose run --rm -it --no-deps --entrypoint claude meetnotes
   ```

   then type `/login`, follow the link, paste the code back, and type `/exit`. When they
   confirm, run step 2 again (fast now).

4. **Sign the bot in to Google.** Google Meet refuses bots without an account. Run this in
   the background:

   ```bash
   bash scripts/setup-local.sh google-login --non-interactive
   ```

   Once it prints *Sign the bot in*, tell the user to open
   <http://localhost:16080/vnc.html?autoconnect=1&resize=scale> in their browser. That is the
   bot's screen, showing a Google sign-in page. They sign in there with **the bot's**
   account. The command finishes by itself when the sign-in is done (15 minutes at most).

5. **Start it:**

   ```bash
   docker compose up -d
   docker compose ps
   docker compose exec meetnotes meetnotes doctor --env-file /config/.env
   ```

   `.env` now holds `COMPOSE_FILE=compose.local.yml`, so plain `docker compose` commands use
   the local stack.

## Step 4B: Hosted Vexa

1. **Install the CLI** (Python 3.11+), from the clone:

   ```bash
   uv tool install --force .    # or: pipx install --force .
   ```

2. **Run the setup:** it checks every key, registers the bot calendar in Vexa and rewrites
   `.env`.

   ```bash
   meetnotes setup --non-interactive
   meetnotes doctor
   ```

   With the Claude subscription, `claude` must be installed and logged in on this computer
   (`claude -p "Reply with OK"` answers). If not, ask the user to run `claude` and `/login`.

3. **Start the worker.**
   - **With an Anthropic API key and Docker:** start it in Docker, so it survives restarts.

     ```bash
     mkdir -p data && sudo chown 1000:1000 data   # the container runs as uid 1000
     docker compose up -d
     ```

   - **Otherwise:** `nohup meetnotes run >> meetnotes.log 2>&1 &`. Tell the user that it
     stops when the computer restarts, and that `meetnotes run` in this folder starts it
     again.

## Step 5: Tell the user

- The bot joins meetings its Google account is **invited to**: invite its email address to a
  Google Meet, Zoom or Teams meeting. The notes arrive a few minutes after the meeting ends,
  in Notion or in `./data/notes/` (`./notes/` when not in Docker).
- Progress: `docker compose exec meetnotes meetnotes status` (Docker) or `meetnotes status`.
- **Everyone in the meeting must know it is recorded.** The bot appears as
  `Notetaker (recording)`.
- On this computer: it must be on and awake at meeting time. On macOS, suggest Docker Desktop >
  Settings > General > *Start Docker Desktop when you sign in*. Only one meeting at a time.
- Update: `git pull && docker compose up -d --build`. Stop: `docker compose down`.
- If bots stop joining signed in (expired Google session):
  `bash scripts/setup-local.sh google-login`.
- To change any answer later, run `bash scripts/setup-local.sh` (or `meetnotes setup`) again.

## Troubleshooting

| Symptom | Cause / fix |
|---|---|
| `Docker has N GB of memory` warning | Raise it to 6 GB or more in Docker Desktop > Settings > Resources. |
| `Vexa did not start in 5 minutes` | `docker compose logs vexa`; often too little memory. |
| `Missing values: …` | Set them in `.env` (Step 3) and run the setup again. |
| `… is not valid` | A key or link was rejected: ask the user for it again. |
| Bot cannot join Meet ("You can't join this video call") | The bot is not signed in to Google: Step 4A.4. |
| Meeting ended with no notes | `meetnotes status` shows the error; `docker compose logs vexa` for transcription errors (Groq limits, bad key). |
