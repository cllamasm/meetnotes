# meetnotes — design

Status: draft for approval · 2026-12-03

## 1. Intent

People want a bot that joins their video meetings and leaves them good meeting
notes afterwards, without paying for a closed SaaS notetaker or babysitting a
pipeline. Open-source building blocks exist (Vexa for the bot and transcription,
Claude for writing notes, Notion for storing them) but wiring them together takes
a day of reading docs.

`meetnotes` is that wiring, packaged so a moderately technical person can go from
zero to "the bot joined my meeting and the notes are in Notion" in about 10
minutes.

The user experience we are aiming for:

1. Create a Google account for the bot (e.g. `acme.notes@gmail.com`).
2. Run `meetnotes setup` once and answer a few questions.
3. From then on: invite the bot's email to any calendar event with a Meet / Zoom /
   Teams link. The bot joins at start time. A few minutes after the meeting ends,
   a meeting-notes page appears in Notion (and/or a Markdown file).

## 2. Goals

- **One flow, end to end:** calendar invite → bot joins → transcript → notes in
  Notion / Markdown, with no manual step after setup.
- **"Invite the bot" is the trigger.** The bot only joins meetings it was invited
  to. This is done by connecting the *bot's own* calendar (not the user's) to
  Vexa via its secret iCal address, so Vexa only ever sees events the bot was
  invited to. No code needed for this part; setup and docs must explain it.
- **Very easy setup:** an interactive `meetnotes setup` wizard that validates every
  key as you enter it, registers the calendar in Vexa, and writes `.env`.
- **Works with hosted or self-hosted Vexa.** Hosted Vexa lets people try it with no
  server; a helper script installs self-hosted Vexa on an Ubuntu VPS.
- **Good notes, consistently:** structured output (summary, decisions, action items
  with owner and due date, open questions), in the language of the meeting.
- **Pluggable:** LLM providers and output destinations sit behind small interfaces
  so adding OpenAI / Gemini / Google Docs later is one new file each.
- **Everything in English** (code, docs, CLI).

## 3. Non-goals (v1)

- Running our own bot or our own transcription. Vexa does both; transcription
  is configured in Vexa (hosted token, Groq, OpenAI, or local Whisper).
- A web UI or dashboard.
- Multi-user / multi-tenant. One deployment = one bot = one owner's notes.
- Real-time notes during the meeting.
- Providers other than Claude (interfaces ready, implementations later).
- Destinations other than Notion and Markdown.
- Vendoring or forking Vexa.

## 4. Anti-goals

- **Silent recording.** The README and setup must tell users to inform
  participants. Default bot name makes it obvious (`"Notetaker (recording)"`),
  configurable.
- **Leaking keys.** Never log secrets; `.env` is git-ignored; the wizard writes it
  with `0600` permissions.
- **Fragile magic.** A meeting that fails to process must be visible (logs +
  `meetnotes status`) and retryable, never silently dropped or processed twice.
- **Using people's claude.ai subscription in a distributed product.** The default
  Claude provider uses an Anthropic API key. A `claude-cli` provider (shells out to
  `claude -p`) exists for personal self-hosted use and is documented as such.

## 5. Constraints and facts about Vexa (verified against docs.vexa.ai, 0.12)

- Base URL: hosted `https://api.cloud.vexa.ai`, self-hosted `http://localhost:18056`.
  Auth header `X-API-Key`.
- Calendar sync: `POST /user/calendars` with
  `{"name","ics_url","auto_join":true,"bot_name"}`; `POST /user/calendars/{id}/sync`
  forces a sync; `GET /user/calendars/{id}/sync` reads status. Bot joins from 60 s
  before to 10 min after start. Only the next occurrence of recurring events is
  tracked (documented limitation).
- Meetings: `GET /meetings?status=completed&limit=&offset=`; statuses
  `idle, scheduled, requested, joining, awaiting_admission, needs_help, active,
  stopping, completed, failed`.
- Transcript: `GET /transcripts/by-id/{meeting_id}` → meeting fields (`id`,
  `platform`, `native_meeting_id`, `status`, `start_time`, `end_time`,
  `constructed_meeting_url`, `data`) + `segments[]` (`speaker`, `text`, `start`,
  `end`, `language`, `completed`, `absolute_start_time`, …).
- Participants: `GET /meetings/{platform}/{native_meeting_id}/participants` →
  `participants[]` with `name`, `email`, `source` (`invite` | `speaker`).
- Calendar event snapshot (incl. title) lives in `data.calendar_sources[].event`;
  no dedicated title field is documented, so we parse it defensively.
- A signed `meeting.completed` webhook exists but its configuration is not
  documented → v1 polls; webhook receiver is a future enhancement.
- Bot chat / speak endpoints are not implemented → we cannot announce the bot
  in-chat; we rely on the bot name.
- Self-hosting: Ubuntu 24.04, Docker ≥ 26, amd64 (bot image is amd64-only),
  `make all` + `make bot`; transcription backend must be configured or `POST /bots`
  returns 503.

## 6. Approaches considered

| | Approach | Trade-off |
|---|---|---|
| **A (chosen)** | Light orchestrator service + setup wizard + optional Vexa installer script. Talks to any Vexa over its API. | Easy to try (hosted Vexa, no server), not coupled to Vexa versions, clean place for providers. Self-hosting Vexa is a separate script run. |
| B | All-in-one bundle with Vexa as a git submodule, one `install.sh`. | Single command, but pinned to Vexa internals, heavier to maintain, forces an amd64 VPS even to try it. |
| C | No code: Claude Code + Vexa MCP + Notion MCP on a cron. | Fastest to build, but non-deterministic output, depends on Claude Code, blocks other providers. |

Carlos picked **A**.

## 7. Design

### 7.1 Stack (builder's call, stated)

- Python 3.12, packaged with `pyproject.toml` (hatchling), installable via
  `pipx install meetnotes` / `uv tool install`, and shipped as a Docker image.
- Minimal runtime dependencies: `requests` (HTTP) and `pydantic` (models).
  Anthropic and Notion are called through their REST APIs directly (small,
  stable surface; no SDK lock-in, easier to add providers). CLI and wizard use
  stdlib `argparse` + `input()`/`getpass`; `.env` is parsed by a tiny loader.
  SQLite via stdlib `sqlite3`. (Revised from typer/httpx/SDKs at plan time:
  fewer moving parts for users, and everything stays testable offline.)
- Tests: `pytest`; HTTP is faked by injecting a fake `requests.Session`.
  Lint: `ruff`. CI: GitHub Actions (lint + tests on push/PR, build Docker image).
- License: MIT.

### 7.2 Components

```
meetnotes/
  cli.py            typer app: setup, run, process, status, doctor
  config.py         Settings (pydantic-settings, reads .env / env vars)
  vexa.py           VexaClient: list completed meetings, get transcript,
                    get participants, calendars CRUD/sync
  transcript.py     segment cleanup → speaker-turn text, metadata extraction
  notes.py          MeetingNotes pydantic model (the contract between stages)
  providers/
    base.py         NotesProvider protocol: generate(transcript, meta) -> MeetingNotes
    anthropic.py    Anthropic API, structured output via tool use (JSON schema
                    from MeetingNotes)
    claude_cli.py   shells out to `claude -p --output-format json` (personal use)
    __init__.py     registry: name -> class
  sinks/
    base.py         NotesSink protocol: publish(notes, meta) -> str (URL/path)
    notion.py       creates a page in a Notion database
    markdown.py     writes YYYY-MM-DD-<slug>.md to a folder
  store.py          SQLite state: meeting_id, status, attempts, error, outputs
  worker.py         poll loop tying it together
  prompts/notes.md  default system prompt (overridable via file path)
scripts/
  install-vexa.sh   self-host Vexa on Ubuntu 24.04
docker-compose.yml  runs meetnotes (state volume, .env)
Dockerfile
README.md, docs/ (setup guide, Google Calendar iCal walkthrough, FAQ)
```

### 7.3 MeetingNotes contract

```
title: str                      # from calendar event, else generated
date: datetime                  # meeting start_time
duration_minutes: int
language: str                   # ISO code, detected from segments
attendees: list[str]            # participants (invite + speaker), deduped
summary: str                    # 3–6 sentences
key_points: list[str]
decisions: list[str]
action_items: list[{task, owner|null, due|null}]
open_questions: list[str]
meeting_url: str|null
```

Notes are written in the meeting's dominant language unless
`MEETNOTES_NOTES_LANGUAGE` is set. The model must not invent owners or dates;
unknowns stay null.

### 7.4 Worker flow

Every `MEETNOTES_POLL_INTERVAL` seconds (default 60):

1. `GET /meetings?status=completed` (paginate until rows older than
   `MEETNOTES_LOOKBACK_DAYS`, default 2, on first run; afterwards stop at the
   first known id).
2. For each meeting not `done` in the store and with attempts < 3:
   a. mark `processing`; fetch transcript + participants.
   b. If the transcript has fewer than `MEETNOTES_MIN_WORDS` (default 50)
      words → mark `skipped` (bot not admitted, empty call). Logged, visible in
      `status`.
   c. Wait until the meeting `end_time` is ≥ 2 min old so late
      `completed: true` segments settle; use only `completed` segments.
   d. provider.generate → MeetingNotes.
   e. For each configured sink: publish; record output URL/path. A sink failing
      does not block the others; the meeting is `done` only when all sinks
      succeeded; failed sinks are retried alone.
   f. mark `done` (or `failed` with the error, attempts+1, exponential backoff).
3. On first ever run, meetings that completed before setup are ignored unless
   `--backfill` is passed (prevents a flood of notes for old meetings).

Idempotency key: Vexa `meeting_id`. Store lives in a Docker volume
(`/data/meetnotes.db`).

### 7.5 Long transcripts

Transcript is rendered as compact speaker turns (`[00:12:03] Jane: …`). If the
rendered text exceeds the provider's budget (default 150k tokens estimated as
chars/4), split into chunks, summarise each into partial notes, then merge in a
final call. Typical 1-hour meetings (~10–15k tokens) are a single call.

### 7.6 Sinks

- **Notion:** user creates an internal integration, shares a page with it; the
  wizard creates a "Meeting Notes" database under that page (properties: Name,
  Date, Attendees (multi-select), Duration, Meeting link, Vexa ID) or accepts an
  existing database id. Page body: Summary, Key points, Decisions, Action items
  (to-do blocks, "owner — due"), Open questions, and a collapsed toggle with the
  full transcript (chunked to Notion's 2000-char rich-text limit / 100 blocks per
  request).
- **Markdown:** front-matter (title, date, attendees, url, vexa_id) + same
  sections + transcript at the end. Default folder `./notes` (Docker volume).

`MEETNOTES_SINKS=notion,markdown` (comma list).

### 7.7 Setup wizard (`meetnotes setup`)

1. Vexa: hosted or self-hosted? → base URL, API key → validated with
   `GET /meetings?limit=1`.
2. Bot calendar: explains creating the bot Google account, the
   "Add invitations: From everyone" setting and where the **Secret address in
   iCal format** is (with the Workspace admin caveat). Takes the ICS URL and bot
   name, calls `POST /user/calendars` + sync, prints how many events imported.
   If a calendar with the same URL exists, reuse it.
3. Claude: provider (`anthropic` default | `claude-cli`), API key validated with a
   tiny request, model (default `claude-sonnet-5-5`).
4. Outputs: Notion (token → validate, pick shared parent page → create DB) and/or
   Markdown folder.
5. Writes `.env` (0600), prints next step (`docker compose up -d` or
   `meetnotes run`).

Non-interactive mode: every value can come from env vars / flags so it is
scriptable.

### 7.8 Other CLI commands

- `meetnotes run` — the worker (what Docker runs).
- `meetnotes process <meeting_id> [--force]` — (re)process one meeting.
- `meetnotes status` — table of recent meetings and their state/outputs/errors.
- `meetnotes doctor` — checks Vexa reachability, calendar sync status, provider
  key, sink access; prints fixes.

### 7.9 `scripts/install-vexa.sh`

For Ubuntu 24.04 amd64: checks arch/OS, installs Docker if missing (≥ 26),
clones Vexa into `/opt/vexa`, asks transcription backend (Groq API key —
recommended; local CPU Whisper; hosted Vexa token), writes it into
`deploy/compose/.env`, rotates default secrets (MinIO, ADMIN_TOKEN,
INTERNAL_API_SECRET), runs `make all` and `make bot`, prints the API key and
`http://localhost:18056`. Idempotent where practical. Pins a Vexa git tag
(configurable) rather than `main`.

### 7.10 Configuration (env)

```
VEXA_BASE_URL, VEXA_API_KEY
MEETNOTES_PROVIDER=anthropic|claude-cli
ANTHROPIC_API_KEY, MEETNOTES_MODEL=claude-sonnet-5-5
MEETNOTES_SINKS=notion,markdown
NOTION_TOKEN, NOTION_DATABASE_ID
MEETNOTES_MARKDOWN_DIR=/data/notes
MEETNOTES_NOTES_LANGUAGE=auto
MEETNOTES_PROMPT_FILE= (optional override)
MEETNOTES_POLL_INTERVAL=60, MEETNOTES_MIN_WORDS=50, MEETNOTES_LOOKBACK_DAYS=2
MEETNOTES_DB_PATH=/data/meetnotes.db, LOG_LEVEL=INFO
```

### 7.11 Testing

- Unit: transcript rendering, metadata extraction (title from ICS snapshot,
  attendees dedupe), MeetingNotes → Notion blocks (limits), Markdown rendering,
  store state machine.
- Integration (mocked HTTP with `respx`): worker processes a completed meeting
  end to end with fake Vexa, fake Anthropic, fake Notion; retries; partial sink
  failure; skip on empty transcript; idempotency.
- Fixtures: realistic Vexa transcript JSON (Spanish and English).
- No live-API tests in CI; `meetnotes doctor` covers live checks.

## 8. Builder's calls (made by Claude, open to correction)

- Project/CLI name `meetnotes`.
- Python + Typer; MIT license; SQLite state; polling (not webhooks) in v1.
- Default model `claude-sonnet-5-5` (good quality/cost for summarisation).
- Notion database (not loose pages) so notes are filterable by date/attendee.
- Full transcript included in a collapsed toggle / at the end of the Markdown.
- Default bot name `Notetaker (recording)`.

- Self-hosted Vexa binds to `127.0.0.1`, so when meetnotes runs in Docker on the
  same host, `docker-compose.yml` uses `network_mode: host` (documented; hosted
  Vexa users can drop it).
- The `claude-cli` provider is supported only when running meetnotes outside
  Docker (`pipx` install) on a machine where `claude` is installed and logged in.

## 9. Left to the builder

- Exact prompt wording (iterate on real transcripts).
- Parsing details of `data.calendar_sources[].event` (verify against a real
  meeting record; fall back to "Meeting on <date>").
- Pinned Vexa tag in the installer (latest stable at build time).

## 10. Open for Carlos

- GitHub owner and repo name, public or private.
