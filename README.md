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

## Quickstart (about 10 minutes, hosted Vexa)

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

   The wizard asks for your Vexa key, the iCal address, your Anthropic key and where to
   publish the notes. It checks every key as you enter it, registers the bot calendar in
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
| `meetnotes process ID [--force]` | Process (or re-process) one Vexa meeting now. |
| `meetnotes status` | Recent meetings, their state, where the notes went, and errors. |
| `meetnotes doctor` | Checks the configuration, Vexa, the bot calendar, the Claude key and the outputs. |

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
  `Meeting link` (url) and `Vexa ID` (number). Anything without a column is written at the
  top of the page. An `Attendees` column can be a person, multi-select or text column; for a
  person column, attendees are matched to Notion users by name or email, which needs the
  integration's *Read user information including email addresses* capability.
- *A new database:* give a parent page and setup creates one with all of those columns.

Each meeting's page has Summary, Key points, Decisions, Action items (to-dos), Open
questions, and the full transcript in a collapsed *Transcript* toggle.

**Markdown.** One file per meeting, `YYYY-MM-DD-<title>-<vexa id>.md`, with YAML
front-matter (title, date, attendees, meeting_url, vexa_id), the same sections, and the
transcript at the end.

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
| `VEXA_BASE_URL` | `https://api.cloud.vexa.ai` | Vexa API (`http://localhost:18056` when self-hosted) |
| `VEXA_API_KEY` | — | Vexa API key |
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

**`claude-cli` provider.** Uses your local Claude Code login (`claude -p`) instead of an API
key. It is meant for personal use on your own machine with a `pipx` install, not inside
Docker and not for a deployment other people use.

## Privacy

- Transcripts and notes go to Vexa (hosted, or your own server), to Anthropic (to write the
  notes) and to the outputs you choose. Nothing else is sent anywhere.
- Keys live only in `.env`, which is written with `0600` permissions and is git-ignored.
  meetnotes never logs keys.
- Inform participants that the meeting is recorded and transcribed.

## Limitations

- Only the next occurrence of a recurring event is tracked by Vexa's calendar sync.
- The bot cannot post in the meeting chat, so its name is how participants know it records.
- Completed meetings are found by polling, not webhooks, so notes arrive a few minutes
  after the meeting ends.

## Roadmap

- More note writers (OpenAI, Gemini) and destinations (Google Docs, email) behind the same
  small interfaces (`providers/`, `sinks/`).
- A webhook receiver for Vexa's `meeting.completed` event, replacing polling.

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
