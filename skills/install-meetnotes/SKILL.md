---
name: install-meetnotes
description: Install, configure and start meetnotes (the meeting bot that writes meeting notes to Notion or Markdown). Use this skill when the user asks to install, set up, launch or reinstall meetnotes.
disable-model-invocation: true
---

# Install meetnotes

meetnotes takes notes of meetings: it sends a bot ([Vexa](https://github.com/Vexa-ai/vexa))
to the meetings its Google account is invited to, and/or receives calls the user records on
their own computer with `meetnotes record`. Claude writes the notes and meetnotes publishes
them to Notion and/or Markdown files. You run the commands; a few steps need the user (Google and Claude sign-ins in
a browser). Tell them when it is their turn, wait for them, and then continue.

## Rules

- **Secrets never pass through you.** API keys, tokens and the bot calendar's iCal address
  (anyone with it can read the calendar) are typed by the user into `.env` in their own
  editor (Step 3). Do not ask for them in the chat, and do not put them in a command. If the
  user pastes one into the chat anyway, do not use it: ask them to put it in `.env` and to
  revoke it and create a new one, since the chat may be stored.
- Never read, print or `cat` `.env` or `vexa.env`, and never commit them. To check a secret,
  only test whether it is set (Step 3).
- Every setup command can be run again safely: it keeps secrets, keys and logins.
- If a step fails, show the user the error, fix the cause and run the step again. Do not
  edit the Vexa patches in `docker/`.

## Step 1: Ask the user

Ask all of this in one go, before you run anything. These are choices: the user answers in
the chat, but **not with any keys** (tell them they will type keys into a file in Step 3):

0. **Mode** (`MEETNOTES_MODE`):
   - **bot**: meetings a bot joins when its Google account is invited (Google Meet, Zoom,
     Teams). Needs Vexa and a Google account for the bot.
   - **record**: calls the user records on their computer with `meetnotes record`
     (microphone and system audio; Slack, WhatsApp, in person...). No bot, no Vexa, no
     Google account. Only meetnotes and the transcription run.
   - **both**.

   With **record**, skip the bot's questions below (Vexa in question 1, and question 5).
1. **Where it runs:**
   - **On this computer** (recommended): bot, transcription and meetnotes in Docker. Needs
     Docker Desktop or Docker Engine and about 16 GB of RAM, and the computer must be on and
     awake at meeting time. Only macOS and Linux.
   - **Hosted Vexa**: the bot runs on vexa.ai (needs a Vexa API key from <https://vexa.ai>);
     only meetnotes runs here. With **record**, this is "only meetnotes, without the local
     stack" (Step 4B), with Groq for the transcription.
2. **Transcription** (on this computer; with **record** or **both**, also for recordings): **Groq** (free tier, API key from
   <https://console.groq.com/keys>), **Whisper on this computer** (free, uses CPU), or **their
   own OpenAI-compatible speech-to-text server** (its URL and model name; whether it needs a
   token).
3. **Claude:** **their Claude subscription** (Pro or Max; they will log in once) or **an
   Anthropic API key** (pay per use, <https://console.anthropic.com>).
4. **Where the notes go:** Markdown files, Notion, or both. For Notion: they create an
   integration at <https://www.notion.so/my-integrations> (its token goes in the file), and
   give the link to a Notion table (or to the page that holds it), or to a page where
   meetnotes creates a new *Meeting Notes* database. The table or page must be shared with the
   integration (in Notion: ••• > Connections). Links are not secret.
5. **The bot's Google account and calendar** (the user does this, about 5 minutes): a new
   Google account only for the bot, never their own. Point them to
   [docs/google-calendar.md](https://github.com/cllamasm/meetnotes/blob/main/docs/google-calendar.md):
   set *Add invitations to my calendar* to **From everyone**, then copy the calendar's
   **Secret address in iCal format** (ends in `basic.ics`), to type into the file in Step 3.
   They may skip it for now; then the bot joins no meetings until they run setup again with
   it.

## Step 2: Get the code

Ask the user where to keep meetnotes (default `~/meetnotes`). This folder stays: the stack
runs from it and stores its data in it, so do not use a temporary folder.

```bash
git clone https://github.com/cllamasm/meetnotes.git ~/meetnotes
cd ~/meetnotes
```

If the folder already holds a clone, run `git pull` there instead.

## Step 3: Fill in `.env`

Define these helpers. They use the script's `env_set`, which keeps `.env` readable only by
the user, and never print a value:

```bash
set_env() { bash -c 'source scripts/setup-local.sh && env_set "${ENV_FILE:-.env}" "$1" "$2"' _ "$1" "$2"; }
missing_env() { bash -c 'source scripts/setup-local.sh; for k; do [ -n "$(env_get "${ENV_FILE:-.env}" "$k")" ] || echo "$k"; done' _ "$@"; }
```

**1. Write the choices yourself** (only what applies), e.g. `set_env MEETNOTES_SINKS markdown`:

| Answer | Lines |
|---|---|
| Mode | `MEETNOTES_MODE=bot`, `record` or `both` |
| Groq | `MEETNOTES_TRANSCRIPTION=groq` |
| Whisper on this computer | `MEETNOTES_TRANSCRIPTION=local` |
| Own server | `MEETNOTES_TRANSCRIPTION=custom`, `STT_URL=…` (the part before `/v1/audio/transcriptions`), `STT_MODEL=…` if given |
| Claude subscription | `MEETNOTES_PROVIDER=claude-cli` |
| Anthropic API key | `MEETNOTES_PROVIDER=anthropic` |
| Markdown / Notion / both | `MEETNOTES_SINKS=markdown`, `notion` or `notion,markdown` |
| Notion | `NOTION_DATABASE_ID=<table link>` or `NOTION_PARENT_PAGE_ID=<page link>` (links as they are) |

**2. Add an empty line for each secret that applies**, e.g. `set_env GROQ_API_KEY ""`:

| Answer | Secret | Where the user gets it |
|---|---|---|
| Groq (on this computer) | `GROQ_API_KEY` | <https://console.groq.com/keys> |
| record or both, Step 4B | `MEETNOTES_TRANSCRIPTION_TOKEN` (a Groq key) | <https://console.groq.com/keys> |
| Own server with a token | `STT_TOKEN` | their server |
| Anthropic API key | `ANTHROPIC_API_KEY` | <https://console.anthropic.com> |
| Hosted Vexa (bot or both) | `VEXA_API_KEY` | <https://vexa.ai> |
| Notion | `NOTION_TOKEN` | <https://www.notion.so/my-integrations> |
| Bot calendar (bot or both, unless skipped) | `MEETNOTES_ICS_URL` | the bot's calendar settings (Step 1.5) |

**3. Ask the user to fill them in.** Give them the full path of `.env` (e.g.
`~/meetnotes/.env`) and the names of the lines to complete, then wait. For example:

> Open `~/meetnotes/.env` in your editor and paste your keys after the `=` on these lines:
> `GROQ_API_KEY`, `NOTION_TOKEN`, `MEETNOTES_ICS_URL`. Save the file and tell me when you're
> done. Please don't paste the keys here in the chat.

(`.env` starts with a dot, so Finder and some file pickers hide it; `open -e ~/meetnotes/.env`
on macOS or `code ~/meetnotes/.env` opens it.)

**4. Check that they are set**, without reading them:

```bash
missing_env GROQ_API_KEY NOTION_TOKEN MEETNOTES_ICS_URL   # prints only the names still empty
```

If any name is printed, ask the user to complete those lines. The setup in Step 4 checks
that each key works; if one is rejected, tell the user which one and ask them to correct it
in `.env`.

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
   the outputs and runs `meetnotes doctor`. The Google sign-in is left for step 4. With
   `MEETNOTES_MODE=record` it builds only meetnotes: no Vexa, key or calendar.

3. **Claude subscription only.** If the setup stops with *Claude Code is not logged in*, the
   user must log in at a terminal (you cannot: it is interactive). Ask them to run, in a
   terminal in the meetnotes folder:

   ```bash
   docker compose run --rm -it --no-deps --entrypoint claude meetnotes
   ```

   then type `/login`, follow the link, paste the code back, and type `/exit`. When they
   confirm, run step 2 again (fast now).

4. **Sign the bot in to Google** (bot or both only). Google Meet refuses bots without an
   account. Run this in the background:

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
   docker compose exec meetnotes meetnotes doctor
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

- **record or both:** install the recorder on this computer, from the clone:
  `uv tool install --force '.[record]'` (or `pipx install --force '.[record]'`), then
  `meetnotes doctor --record` from the meetnotes folder. On macOS the user must set up
  BlackHole and a Multi-Output Device first (README, *Record from your computer*). To record
  a call: `meetnotes record` in the meetnotes folder, Ctrl+C at the end. No bot joins, so
  they must tell the other participants they are recording.
- **bot or both:** the bot joins meetings its Google account is **invited to**: invite its email address to a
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
| `Missing values: …` | Choices: set them (Step 3.1). Secrets: ask the user to fill them in `.env` (Step 3.3). Then run the setup again. |
| `… is not valid` | A key or link was rejected: ask the user to correct that line in `.env` (never in the chat). |
| Bot cannot join Meet ("You can't join this video call") | The bot is not signed in to Google: Step 4A.4. |
| Meeting ended with no notes | `meetnotes status` shows the error; `docker compose logs vexa` for transcription errors (Groq limits, bad key). |
