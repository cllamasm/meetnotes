# meetnotes

A meeting bot that writes your meeting notes.

Invite the bot's email to a Google Meet, Zoom or Teams meeting. The bot
([Vexa](https://github.com/Vexa-ai/vexa)) joins at start time and transcribes the call.
A few minutes after the meeting ends, Claude turns the transcript into structured notes
— summary, key points, decisions, action items (with owner and due date when someone said
them) and open questions — and meetnotes publishes them to **Notion** and/or
**Markdown** files.

```
calendar invite ─► Vexa bot joins ─► transcript ─► Claude writes notes ─► Notion / Markdown
```

- **The invite is the trigger.** The bot has its own Google account; it only joins meetings
  it was invited to.
- **Hosted or self-hosted Vexa.** Try it with hosted Vexa and no server, or run everything
  on your own VPS.
- **Notes in the meeting's language**, never with invented owners or dates.
- **Reliable:** each meeting is processed once; failures are visible in `meetnotes status`
  and retried.
- **Or no bot at all.** For calls a bot cannot join (Slack, WhatsApp, in person...),
  `meetnotes record` records your own computer's microphone and system audio, and the
  recording gets the same notes. See [Record from your computer](#record-from-your-computer-no-bot).

**Three modes.** Setup asks first which you want (`MEETNOTES_MODE`):

| Mode | Takes notes of | Needs |
|---|---|---|
| `bot` (default) | meetings the bot is invited to | Vexa (hosted or your own) and a Google account for the bot |
| `record` | calls you record with `meetnotes record` | a Groq API key or a Whisper server; **no Vexa, no Google account** |
| `both` | either, as you choose for each meeting | all of the above |

Do not use both on the same meeting: you would get two sets of notes.

## Install with an AI agent

Tell your coding agent (Claude Code, Codex, Cursor...):

> Run this skill: <https://github.com/cllamasm/meetnotes/blob/main/skills/install-meetnotes/SKILL.md>

It asks you a few questions, installs and starts meetnotes, and tells you when a step needs
you (signing the bot in to Google, logging in to Claude).

## Quickstart (about 10 minutes, hosted Vexa)

This is the `bot` mode. For `record` only, skip step 1: `meetnotes setup` asks for no Vexa
key or calendar, but for a Groq API key; then follow
[Record from your computer](#record-from-your-computer-no-bot).

You need: Python 3.11+ (or Docker), a [Vexa API key](https://vexa.ai), an
[Anthropic API key](https://console.anthropic.com), and a Google account for the bot.

1. **Create the bot's Google account and calendar.** Follow
   [docs/google-calendar.md](docs/google-calendar.md) (5 minutes): create the account, set
   *Add invitations to my calendar* to **From everyone**, and copy the calendar's
   **Secret address in iCal format**.

2. **Install and configure:**

   ```bash
   pipx install git+https://github.com/cllamasm/meetnotes   # or: uv tool install ...
   mkdir meetnotes && cd meetnotes
   meetnotes setup
   ```

   The wizard asks for the mode, your Vexa key, the iCal address, your Anthropic key and
   where to publish the notes. It checks every key as you enter it, registers the bot calendar in
   Vexa and writes `.env` (readable only by you).

3. **Run it:**

   ```bash
   meetnotes run
   ```

   Or with Docker, from a clone of this repository (after `meetnotes setup` wrote `.env`
   there, or after you copied `.env.example` to `.env` and filled it in):

   ```bash
   mkdir -p data && sudo chown 1000:1000 data   # the container runs as uid 1000
   docker compose up -d
   ```

4. **Invite the bot** to a meeting. When the meeting ends, the notes appear in Notion or in
   `./notes/` (`./data/notes/` with Docker). Check progress with `meetnotes status`.

> **Tell people they are being recorded.** The bot shows up as a participant named
> `Notetaker (recording)` by default; keep a name that makes recording obvious, and mention
> it at the start of the meeting. Recording laws differ by country; you are responsible for
> getting consent.

## Commands

| Command | What it does |
|---|---|
| `meetnotes setup` | Interactive setup; validates keys, registers the bot calendar in Vexa, writes `.env`. `--non-interactive` reads every value from environment variables. |
| `meetnotes run` | The worker: polls Vexa for finished meetings and publishes notes. `--backfill` also processes meetings that ended before the first run. |
| `meetnotes process ID [--force]` | Process (or re-process) one meeting now: a Vexa id (`42`), or `local:ID` for a recording. |
| `meetnotes status` | Recent meetings, their state, where the notes went, and errors. |
| `meetnotes doctor` | Checks the configuration, Vexa, the bot calendar, the Claude key, the outputs and the transcription of recordings. `--record` checks only `meetnotes record` on this computer: the recording endpoint and the audio devices. |
| `meetnotes record [--title T] [--language L]` | Records this computer's microphone and system audio until Ctrl+C, and sends it to meetnotes (no bot). `--flush` sends audio left over from earlier recordings. |
| `meetnotes stop` | Stops a running `meetnotes record` from another terminal. |

All commands accept `--env-file PATH` (default `.env`).

## How it works

1. Every minute, meetnotes lists completed meetings in Vexa.
2. It waits two minutes after a meeting ends, so the last transcript segments settle.
3. Meetings with fewer than 50 words (bot not admitted, empty call) are marked `skipped`.
   Transcripts with long stretches without speech (5 minutes by default; 10 at the start,
   since people join late) get a warning: transcription probably stopped, for example
   because the transcription provider hit a usage limit. The warning shows in
   `meetnotes status` and at the top of the published notes.
4. The transcript goes to Claude, which returns structured notes. Very long transcripts are
   split into parts and merged.
5. The notes are published to each output. If one output fails, the others still publish
   and only the failed one is retried (up to 3 attempts, with backoff).

State lives in a small SQLite file (`meetnotes.db`; `/data/meetnotes.db` in Docker), so a
meeting is never processed twice. On the very first run, meetings that ended before setup
are ignored unless you pass `--backfill`.

## Outputs

**Notion.** Create an internal integration at
<https://www.notion.so/my-integrations> and share a page or a table with it (in Notion:
••• > Connections). `meetnotes setup` then either uses **your own table** or creates a
**Meeting Notes** database for you:

- *Your own table:* paste the link to the table, or to the page that contains it. Each
  meeting becomes a new row. meetnotes fills the columns your table has: the title column
  (whatever it is called) and any of `Date` (date), `Attendees`, `Duration (min)` (number),
  `Meeting link` (url) and `Vexa ID` (number; left empty for recordings made with
`meetnotes record`). Anything without a column is written at the
  top of the page. An `Attendees` column can be a person, multi-select or text column; for a
  person column, attendees are matched to Notion users by name or email, which needs the
  integration's *Read user information including email addresses* capability.
- *A new database:* give a parent page and setup creates one with all of those columns.

Each meeting's page has Summary, Key points, Decisions, Action items (to-dos), Open
questions, and the full transcript in a collapsed *Transcript* toggle.

**Markdown.** One file per meeting, `YYYY-MM-DD-<title>-<vexa id>.md`, with YAML
front-matter (title, date, attendees, meeting_url, vexa_id), the same sections, and the
transcript at the end. Recordings made with `meetnotes record` are named
`YYYY-MM-DD-<title>-local-<id>.md` and have `local_id` instead of `vexa_id`.

## Record from your computer (no bot)

For calls where you cannot or do not want to add a bot (Slack huddles, WhatsApp, a phone
call through your computer, a meeting in a room), meetnotes can record **your own
computer**: your microphone (you) and the system audio (everyone else in the call). The
recording goes through the same pipeline as the bot's: transcription, Claude, Notion or
Markdown.

```bash
docker compose up -d      # as usual; meetnotes keeps running
meetnotes record          # on your computer, when the call starts
# ... the call ...
Ctrl+C                    # when it ends; the notes follow a few minutes later
```

> **Consent.** No bot joins the call, so nobody sees that it is being recorded. Tell the
> other participants that you are recording and transcribing it, and ask for their consent
> where the law requires it.

**How it works.** Docker cannot hear your computer's audio, so recording is split in two:

- `meetnotes record` runs on your computer. It records two tracks, microphone and system
  audio, cuts them into 30-second chunks and sends them to meetnotes as it goes. Each chunk
  is written to disk first and deleted only once meetnotes has it: if the container is down,
  nothing is lost; the chunks are resent when it answers (or later with
  `meetnotes record --flush`). It needs no Groq, Anthropic or Notion keys.
- The meetnotes container receives the chunks on `127.0.0.1:18090` (only reachable from
  your computer, and only with `MEETNOTES_INGEST_TOKEN`), transcribes each one as it arrives,
  and keeps the audio and transcripts in `data/recordings`. When the recording ends (Ctrl+C,
  `meetnotes stop`, or 30 minutes without audio), it writes the notes like for any meeting.
  `meetnotes status` lists recordings as `local:ID`; re-run one with
  `meetnotes process local:ID --force`.

In the transcript you appear under `MEETNOTES_SPEAKER_NAME` (default `Me`) and everyone
else as `Others`: the system audio is a single mix, so the people in it cannot be told
apart. Claude names the meeting (`--title "..."` sets the title yourself) and detects the
language (`--language es` sets it).

### Install

1. Set up and start meetnotes with the `record` or `both` mode (`bash scripts/setup-local.sh`,
   or `meetnotes setup` and `docker compose up -d`). Setup writes `MEETNOTES_INGEST_TOKEN`
   to `.env`.
   - All-local stack: recordings use the transcription you chose there (Groq or Whisper).
   - Otherwise: setup asks for a Groq API key (<https://console.groq.com/keys>); or set the
     `MEETNOTES_TRANSCRIPTION_*` variables below for another service.
2. Install the recorder on your computer, with the `record` extra (it adds the `soundcard`
   and `numpy` libraries, which the Docker image does not need):

   ```bash
   pipx install 'meetnotes[record] @ git+https://github.com/cllamasm/meetnotes'
   # or, from a clone of this repository:  pipx install '.[record]'
   ```

3. Set up the system audio for your operating system (below), then check everything:

   ```bash
   meetnotes doctor --record
   ```

Run `meetnotes record` from the folder with meetnotes' `.env` (it reads
`MEETNOTES_INGEST_TOKEN` from there), or pass `--env-file PATH`.

### System audio on each operating system

**Windows.** Nothing to set up: meetnotes records the default output device through WASAPI
loopback. Start recording after choosing the speakers or headphones the call plays on.

**Linux.** Works with PulseAudio, or PipeWire with `pipewire-pulse` (the default on current
desktops): meetnotes records the *monitor* of the default output. `pactl list short sources`
should list a `....monitor` source. The `soundcard` library needs `libpulse`
(`sudo apt install libpulse0` on Debian/Ubuntu if it is missing).

**macOS.** macOS cannot record system audio by itself; the free virtual device
[BlackHole](https://existential.audio/blackhole/) provides it, and a *Multi-Output Device*
sends the sound both to your speakers or headphones (so you still hear the call) and to
BlackHole (so meetnotes records it):

1. Install BlackHole 2ch: `brew install blackhole-2ch` (or the installer from
   <https://existential.audio/blackhole/>). Restart the computer if it does not show up.
2. Open **Audio MIDI Setup** (Applications > Utilities).
3. Click **+** at the bottom left > **Create Multi-Output Device**.
4. In the new device, tick your speakers or headphones **and** *BlackHole 2ch*. Set your
   speakers or headphones as the **Primary Device**, and tick **Drift Correction** for
   BlackHole 2ch.
5. Before a call: **System Settings > Sound > Output** > *Multi-Output Device* (or
   Option-click the volume icon in the menu bar). macOS cannot change the volume of a
   Multi-Output Device with the keyboard; use the call app's volume, or set the output back
   to your speakers after the call.
6. In the call app, leave the microphone as your real microphone. meetnotes finds BlackHole
   by name (`MEETNOTES_SYSTEM_DEVICE` chooses another device).

The first recording asks for permission to use the microphone: allow it for your terminal.

**Tips.** Use headphones: with speakers, your microphone also picks up the other people,
who then appear twice in the transcript (once as you). Pick other devices with
`MEETNOTES_MIC_DEVICE` / `MEETNOTES_SYSTEM_DEVICE` (part of the name, as
`meetnotes doctor --record` shows them).

## Everything on your computer

Run the bot, the transcription and meetnotes on your own computer (macOS or Linux, Docker
Desktop or Docker Engine, 16 GB of RAM recommended for the bot), using your Claude
subscription (Pro or Max) or, if you prefer, an Anthropic API key. In the `record` mode
there is no bot: only the meetnotes container (and local Whisper, if you choose it) runs,
and steps 3 to 5 below are skipped. With the subscription and Groq's free tier or
local Whisper, there is nothing to pay beyond the subscription.

```bash
git clone https://github.com/cllamasm/meetnotes && cd meetnotes
bash scripts/setup-local.sh     # once: about 10 minutes the first time
docker compose up -d            # from then on
```

The script:

1. asks the mode (`bot`, `record` or `both`, see above) and checks Docker;
2. asks how to transcribe (meetings and recordings): **Groq** (free tier or paid, about $0.04 per hour of audio),
   **Whisper on this computer** (free, uses CPU during meetings; default model
   `Systran/faster-whisper-small`, multilingual), or **your own speech-to-text server**
   (any OpenAI-compatible URL);
3. generates every secret into `vexa.env` and starts [Vexa Lite](https://github.com/Vexa-ai/vexa)
   (the whole bot and API in one container, plus PostgreSQL and MinIO);
4. creates the Vexa API key for meetnotes;
5. signs the bot in to **its own Google account** (create one only for the bot, never use
   yours): Google Meet refuses bots that join without an account. You open the bot's screen
   at `http://localhost:16080` in your browser and sign in there once; the session is kept in
   MinIO and every bot joins as that account. If it expires, run
   `bash scripts/setup-local.sh google-login`;
6. asks how to use Claude: **your subscription** (it opens Claude Code inside the meetnotes
   container so you log in once with `/login`; the login is kept in a Docker volume) or **an
   Anthropic API key** (pay per use; asked and checked in the next step);
7. runs `meetnotes setup --local` for the bot's calendar and where the notes go, then
   `meetnotes doctor`.

The bot's containers (PostgreSQL, MinIO, Vexa) are in the `bot` compose profile, which the
script adds to `COMPOSE_PROFILES` only in the `bot` and `both` modes. To change the mode,
run the script again and answer `y` when it asks.

`bash scripts/setup-local.sh --non-interactive` asks nothing and takes every answer from
environment variables or `.env` (the agent skill uses it; the variables are listed at the top
of the script). The Claude login still needs you at a terminal.

To switch between the subscription and an API key later, run the script again and answer
`y` when it asks whether to change Claude. It writes `COMPOSE_FILE=compose.local.yml` into `.env`, so plain `docker compose` commands use
the local stack. Re-running the script is safe: secrets, the API key and the Claude login are
kept; it only asks again what you choose to change.

Good to know:

- **With the bot, the computer must be on and awake at meeting time**: the bot joins from
  it. On macOS,
  enable Docker Desktop > Settings > General > *Start Docker Desktop when you sign in*, so
  everything comes back after a restart.
- **One meeting at a time**: Vexa Lite shares one virtual display between bots.
- Only the Vexa API (`127.0.0.1:18056`), the bot's screen (`127.0.0.1:16080`) and the
  recording endpoint (`127.0.0.1:18090`) are published, and only on this computer.
- Vexa runs from a small image built on Vexa Lite that adds the `aws` CLI
  (`docker/vexa-lite.Dockerfile`), which the signed-in bot needs to load its session.
- MinIO no longer publishes free images, so the stack uses Chainguard's free MinIO build
  (`latest` tag only).
- Update: `git pull && docker compose up -d --build`. Stop: `docker compose down`.
  `docker compose down -v` also deletes the meetings database, the recordings, the Claude
  login and the bot's Google session.

## Self-hosting Vexa

Vexa can run on your own Ubuntu 24.04 amd64 server (4 GB RAM or more, Docker 26+):

```bash
git clone https://github.com/cllamasm/meetnotes && cd meetnotes
sudo bash scripts/install-vexa.sh
```

The script installs Docker if needed, checks out a pinned Vexa release into `/opt/vexa`
(override with `VEXA_REF`), generates the stack's secrets, asks for a transcription backend
(a Groq API key is recommended; local CPU Whisper and a hosted Vexa token also work), and
starts Vexa. It prints your Vexa API key; the API is at `http://localhost:18056`.

Then run `meetnotes setup` and choose *self-hosted*. Vexa's API listens on `127.0.0.1`
only, so if meetnotes runs in Docker on the same machine, uncomment
`network_mode: host` in `docker-compose.yml`.

## Configuration

`meetnotes setup` writes these to `.env`; environment variables override the file.

| Variable | Default | Meaning |
|---|---|---|
| `MEETNOTES_MODE` | `bot` (unset: deduced from the keys) | `bot`, `record` or `both`: see [the modes](#meetnotes) |
| `VEXA_BASE_URL` | `https://api.cloud.vexa.ai` | Vexa API (`http://localhost:18056` when self-hosted) |
| `VEXA_API_KEY` | — | Vexa API key (`bot` and `both` modes) |
| `MEETNOTES_PROVIDER` | `anthropic` | `anthropic` (API key) or `claude-cli` (see below) |
| `ANTHROPIC_API_KEY` | — | Anthropic API key |
| `MEETNOTES_MODEL` | `claude-sonnet-5-5` | Claude model |
| `MEETNOTES_SINKS` | `markdown` | `notion`, `markdown` or `notion,markdown` |
| `NOTION_TOKEN` | — | Notion integration token |
| `NOTION_DATABASE_ID` | — | Notion database for the notes |
| `MEETNOTES_MARKDOWN_DIR` | `./notes` | Folder for Markdown notes |
| `MEETNOTES_NOTES_LANGUAGE` | `auto` | `auto` = language of the meeting, or e.g. `en`, `es` |
| `MEETNOTES_PROMPT_FILE` | — | Your own system prompt (start from `src/meetnotes/prompts/notes.md`) |
| `MEETNOTES_POLL_INTERVAL` | `60` | Seconds between polls |
| `MEETNOTES_MIN_WORDS` | `50` | Shorter transcripts are skipped |
| `MEETNOTES_LOOKBACK_DAYS` | `2` | How far back to look for completed meetings |
| `MEETNOTES_GAP_MINUTES` | `5` | Warn when the transcript has this many minutes without speech |
| `MEETNOTES_DB_PATH` | `./meetnotes.db` | State database |
| `LOG_LEVEL` | `INFO` | Logging level |
| `MEETNOTES_INGEST_TOKEN` | — | Token of the recording endpoint (`meetnotes record`); generated by setup in the `record` and `both` modes |
| `MEETNOTES_INGEST_PORT` | `18090` | Port of the recording endpoint (published on `127.0.0.1` only) |
| `MEETNOTES_INGEST_URL` | `http://127.0.0.1:<port>` | Where `meetnotes record` sends audio |
| `MEETNOTES_TRANSCRIPTION_URL` | `https://api.groq.com/openai/v1` | OpenAI-compatible speech-to-text for recordings (`…/audio/transcriptions`); e.g. `http://whisper:8000/v1` or `http://groq-proxy:8080/openai/v1` in the all-local stack |
| `MEETNOTES_TRANSCRIPTION_TOKEN` | — | Its API key (a Groq key by default) |
| `MEETNOTES_TRANSCRIPTION_MODEL` | `whisper-large-v3-turbo` | Its model |
| `MEETNOTES_SPEAKER_NAME` | `Me` | Your name in transcripts of recordings |
| `MEETNOTES_MIC_DEVICE` / `MEETNOTES_SYSTEM_DEVICE` | system default / loopback, BlackHole on macOS | Audio devices `meetnotes record` uses (part of the name) |
| `MEETNOTES_RECORD_IDLE_MINUTES` | `30` | A recording with no audio for this long counts as finished |
| `MEETNOTES_RECORDINGS_DIR` | `recordings` next to the database | Where the container keeps recorded audio |

**`claude-cli` provider.** Uses a Claude Code login (`claude -p`), and so your Claude
subscription, instead of an API key. It is meant for personal use: on your own machine with a
`pipx` install, or in the all-local Docker stack below, where the login is kept in the
container. Not for a deployment other people use.

## Privacy

- Transcripts and notes go to Vexa (hosted, or your own server), to Anthropic (to write the
  notes) and to the outputs you choose. Nothing else is sent anywhere.
- Keys live only in `.env`, which is written with `0600` permissions and is git-ignored.
  meetnotes never logs keys.
- Inform participants that the meeting is recorded and transcribed. With
  `meetnotes record` no bot is visible, so telling them is up to you.
- Audio from `meetnotes record` goes from your computer only to your meetnotes container
  (on `127.0.0.1`), then to the transcription service you configured. The container keeps it
  in `data/recordings` so a recording can be processed again; delete old folders there when
  you no longer need them.

## Limitations

- Only the next occurrence of a recurring event is tracked by Vexa's calendar sync.
- The bot cannot post in the meeting chat, so its name is how participants know it records.
- Completed meetings are found by polling, not webhooks, so notes arrive a few minutes
  after the meeting ends.
- `meetnotes record` hears the other participants as one mixed track, so they all appear
  as `Others`. A word spoken across two 30-second chunks may be cut.

## Roadmap

- More note writers (OpenAI, Gemini) and destinations (Google Docs, email) behind the same
  small interfaces (`providers/`, `sinks/`).
- A webhook receiver for Vexa's `meeting.completed` event, replacing polling.
- `meetnotes record` taking the title and attendees from the calendar event in progress.

## Development

```bash
python -m venv .venv && source .venv/bin/activate
pip install -e ".[dev]"
pytest -q
ruff check .
```

Tests never touch the network: HTTP clients take a `session`, and the tests inject
`tests/fakes.py::FakeSession`.

## License

MIT © Carlos Llamas Martínez
