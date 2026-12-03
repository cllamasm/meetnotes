# meetnotes Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** A pip/Docker-installable service that turns Vexa meeting transcripts into structured meeting notes (Claude) published to Notion and/or Markdown, plus a setup wizard and a Vexa self-host script.

**Architecture:** Small Python package `meetnotes`. A poll worker lists completed Vexa meetings, renders the transcript, asks a `NotesProvider` for a `MeetingNotes` object, and publishes it through one or more `NotesSink`s. SQLite tracks per-meeting state for idempotency and retries.

**Tech Stack:** Python ≥3.11, requests, pydantic v2, sqlite3, argparse, pytest, ruff, Docker.

**Spec:** `docs/superpowers/specs/2026-12-03-meetnotes-design.md`

## Global Constraints

- All code, docs and CLI text in English.
- Runtime deps only `requests>=2.31`, `pydantic>=2.6`. Dev deps `pytest`, `ruff`.
- Package layout `src/meetnotes/`, tests in `tests/`, `python -m meetnotes` and console script `meetnotes`.
- Every HTTP client takes an optional `session: requests.Session`; tests inject `tests/fakes.py::FakeSession`. No live network in tests.
- Never log secrets; `.env` written with mode `0600`; `.env` in `.gitignore`.
- Defaults: poll 60 s, min words 50, lookback 2 days, max attempts 3, settle 120 s after `end_time`, model `claude-sonnet-5-5`, bot name `Notetaker (recording)`, Vexa hosted URL `https://api.cloud.vexa.ai`, self-hosted `http://localhost:18056`.
- Vexa endpoints exactly as spec §5.

## Review Focus

1. Transcript with only `completed:false` segments or empty segments → meeting `skipped`, never sent to the LLM (test in Task 6).
2. Calendar snapshot missing/odd shape (`data` absent, `calendar_sources` empty, event without SUMMARY) → title falls back to `Meeting on YYYY-MM-DD` (test in Task 3).
3. Notion text longer than 2000 chars per rich_text and >100 blocks per request → split/appended in batches (test in Task 5).
4. One sink fails, the other succeeds → meeting `failed`-partial, retry republishes only the failed sink (test in Task 6).
5. LLM returns notes with invented owners? Can't test the model; but provider output not matching schema (missing keys, extra text around JSON) → clean error, attempt counted, no crash (test in Task 4).

---

### Task 1: Scaffold, config, fakes

**Files:** Create `pyproject.toml`, `.gitignore`, `src/meetnotes/__init__.py`, `src/meetnotes/__main__.py`, `src/meetnotes/config.py`, `tests/fakes.py`, `tests/test_config.py`, `LICENSE` (MIT, Carlos Llamas Martínez).

**Interfaces — Produces:**
- `config.load_env_file(path: Path) -> dict[str,str]` (KEY=VALUE, `#` comments, optional quotes).
- `config.Settings` (pydantic BaseModel) fields per spec §7.10: `vexa_base_url, vexa_api_key, provider="anthropic", anthropic_api_key=None, model="claude-sonnet-5-5", sinks: list[str]=["markdown"], notion_token=None, notion_database_id=None, markdown_dir=Path("./notes"), notes_language="auto", prompt_file: Path|None, poll_interval=60, min_words=50, lookback_days=2, db_path=Path("./meetnotes.db"), log_level="INFO"`.
- `Settings.from_env(env: Mapping[str,str] | None = None, env_file: Path | None = Path(".env")) -> Settings` — process env overrides file; `MEETNOTES_SINKS` comma-split.
- `Settings.validate_for_run() -> list[str]` — human-readable problems (missing key for chosen provider/sink).
- `tests/fakes.py::FakeSession` — `.route(method, url_substring, json=..., status=200)`, records `.calls`; returns objects with `.status_code`, `.json()`, `.text`, `.raise_for_status()`.

- [ ] Tests: `test_env_file_parsing` (comments, quotes, blank lines), `test_env_overrides_file`, `test_sinks_comma_list`, `test_validate_for_run_reports_missing_anthropic_key`, `test_validate_for_run_reports_missing_notion_db_when_notion_sink`.
- [ ] Run `pytest -q` → fail; implement; pass.
- [ ] Commit `feat: project scaffold and settings`.

### Task 2: Vexa client

**Files:** Create `src/meetnotes/vexa.py`, `tests/test_vexa.py`.

**Interfaces — Produces:** `VexaClient(base_url: str, api_key: str, session=None)` with
`ping() -> None` (GET `/meetings?limit=1`, raises `VexaError` on non-2xx),
`iter_completed_meetings(since: datetime) -> Iterator[dict]` (pages `GET /meetings?status=completed&limit=50&offset=n`, stops when a row's `end_time` < since or page empty),
`get_transcript(meeting_id: int) -> dict` (`/transcripts/by-id/{id}`),
`get_participants(platform: str, native_id: str) -> list[dict]` (returns `[]` on 404),
`list_calendars() -> list[dict]`, `add_calendar(name, ics_url, bot_name, auto_join=True) -> dict`, `sync_calendar(calendar_id) -> dict`, `calendar_sync_status(calendar_id) -> dict`.
Header `X-API-Key`; timeouts 30 s; `VexaError(message, status)`.

- [ ] Tests: `test_sends_api_key_header`, `test_iter_completed_pages_and_stops_at_since`, `test_participants_404_returns_empty`, `test_add_calendar_posts_body` (exact body keys), `test_error_raises_vexa_error_with_status`.
- [ ] Implement, pass, commit `feat: vexa client`.

### Task 3: Transcript rendering + metadata + notes model

**Files:** Create `src/meetnotes/notes.py`, `src/meetnotes/transcript.py`, `tests/fixtures/transcript_es.json`, `tests/fixtures/transcript_en.json`, `tests/test_transcript.py`.

**Interfaces — Produces:**
- `notes.ActionItem(task: str, owner: str|None=None, due: str|None=None)`; `notes.MeetingNotes` fields per spec §7.3 (title, date, duration_minutes, language, attendees, summary, key_points, decisions, action_items, open_questions, meeting_url) with list defaults `[]`; `notes.LLMNotes` = the subset the LLM fills (summary, key_points, decisions, action_items, open_questions, title_suggestion: str|None).
- `transcript.MeetingMeta(meeting_id:int, platform, native_id, title, date: datetime, duration_minutes:int, language:str, attendees:list[str], meeting_url:str|None)`.
- `transcript.completed_segments(segments) -> list[dict]`; `transcript.word_count(segments) -> int`.
- `transcript.render(segments) -> str` — merge consecutive segments of the same speaker; line format `[HH:MM:SS] Speaker: text` using `start` seconds; unknown speaker `Speaker`.
- `transcript.extract_meta(record: dict, participants: list[dict]) -> MeetingMeta` — title from `data.calendar_sources[*].event` keys `summary|SUMMARY|title` (first non-empty) else `Meeting on YYYY-MM-DD`; attendees = participant names (fallback email local part) + distinct speakers, deduped case-insensitively, order preserved; language = most common segment `language`, default `"en"`; duration from start/end.

- [ ] Tests: `test_render_merges_same_speaker`, `test_render_timestamp_format` (`[01:02:03]`), `test_only_completed_segments`, `test_title_from_calendar_snapshot`, `test_title_fallback_when_no_calendar_data` (also `data` missing entirely), `test_attendees_dedup_invite_and_speaker`, `test_language_majority`.
- [ ] Implement, pass, commit `feat: transcript rendering and meeting metadata`.

### Task 4: Providers (Anthropic, claude-cli) + prompt + chunking

**Files:** Create `src/meetnotes/providers/__init__.py`, `providers/base.py`, `providers/anthropic.py`, `providers/claude_cli.py`, `src/meetnotes/prompts/notes.md`, `tests/test_providers.py`.

**Interfaces:**
- Consumes `LLMNotes`, `MeetingMeta`.
- Produces `base.NotesProvider` Protocol `generate(transcript: str, meta: MeetingMeta) -> LLMNotes`; `base.ProviderError`; `base.build_user_prompt(transcript, meta, notes_language) -> str`; `base.load_system_prompt(path: Path|None) -> str` (package resource default).
- `providers.get_provider(settings, session=None) -> NotesProvider`.
- `AnthropicProvider(api_key, model, notes_language, system_prompt, session=None, max_chars=600_000)`: POST `https://api.anthropic.com/v1/messages`, headers `x-api-key`, `anthropic-version: 2023-06-01`; forces a single tool `record_meeting_notes` whose `input_schema` = `LLMNotes.model_json_schema()` via `tool_choice {"type":"tool","name":...}`; parse the `tool_use` block input with `LLMNotes.model_validate`; on validation error raise `ProviderError`. `max_tokens` 4096. If `len(transcript) > max_chars`: split on line boundaries into chunks, generate partial notes per chunk, then a merge call whose user prompt contains the partial notes JSON.
- `ClaudeCliProvider(model, notes_language, system_prompt, runner=subprocess.run)`: runs `claude -p --output-format json` with prompt on stdin asking for JSON only; extracts the first `{...}` JSON object from the `result` field; validates; `ProviderError` on failure or missing binary.
- Prompt rules (copy into `prompts/notes.md`): write in the meeting language unless told otherwise; never invent owners/dates (null); decisions only if explicitly agreed; concise bullets; no content not in transcript.

- [ ] Tests: `test_anthropic_request_shape` (headers, tool_choice name, schema present, model), `test_anthropic_parses_tool_use`, `test_anthropic_invalid_tool_input_raises_provider_error`, `test_anthropic_http_error_raises_provider_error`, `test_chunking_makes_n_plus_one_calls`, `test_claude_cli_extracts_json_with_surrounding_text`, `test_claude_cli_missing_binary_raises`, `test_user_prompt_includes_language_instruction`.
- [ ] Implement, pass, commit `feat: claude providers`.

### Task 5: Sinks (Markdown, Notion)

**Files:** Create `src/meetnotes/sinks/__init__.py`, `sinks/base.py`, `sinks/markdown.py`, `sinks/notion.py`, `tests/test_sinks.py`.

**Interfaces:**
- Produces `base.NotesSink` Protocol: `name: str`; `publish(notes: MeetingNotes, transcript: str, meta: MeetingMeta) -> str` (URL or path); `base.SinkError`.
- `sinks.get_sinks(settings, session=None) -> list[NotesSink]`.
- `MarkdownSink(directory: Path)`: file `YYYY-MM-DD-<slug>-<meeting_id>.md`; YAML front-matter (title, date ISO, attendees, meeting_url, vexa_id); sections `## Summary`, `## Key points`, `## Decisions`, `## Action items` (`- [ ] task — owner — due`, omit missing parts), `## Open questions`, `## Transcript`. Empty sections render `_None._`. Overwrites same meeting file.
- `NotionSink(token, database_id, session=None)`: `Notion-Version: 2022-06-28`; `POST /v1/pages` with properties `Name`(title), `Date`(date), `Attendees`(multi_select, commas stripped), `Duration (min)`(number), `Meeting link`(url), `Vexa ID`(number); children headings + bullets + `to_do` items; transcript inside a `toggle` heading "Transcript". Rich text split at 2000 chars; first request ≤100 blocks, remainder via `PATCH /v1/blocks/{id}/children` in ≤100 batches (toggle children appended the same way). Returns page `url`.
- `notion.create_database(token, parent_page_id, session=None) -> str` (database titled "Meeting Notes" with the properties above; used by the wizard). `notion.check_access(token, database_id, session=None) -> None`.

- [ ] Tests: `test_markdown_file_name_and_sections`, `test_markdown_action_item_format`, `test_markdown_empty_section_placeholder`, `test_notion_properties`, `test_notion_splits_long_rich_text_2000`, `test_notion_batches_over_100_blocks` (assert follow-up PATCH calls), `test_create_database_schema`.
- [ ] Implement, pass, commit `feat: markdown and notion sinks`.

### Task 6: State store + worker

**Files:** Create `src/meetnotes/store.py`, `src/meetnotes/worker.py`, `tests/test_worker.py`.

**Interfaces:**
- `Store(path: Path)`: table `meetings(meeting_id PK, status, attempts, error, outputs_json, next_attempt_at, updated_at)` + `meta(key PK, value)`. Methods `get(id) -> dict|None`, `mark(id, status, error=None, outputs: dict|None=None, attempts_inc=False, next_attempt_at=None)`, `recent(limit=20) -> list[dict]`, `get_meta(key)`, `set_meta(key, value)`. Statuses: `processing, done, skipped, failed, pending_settle`.
- `Worker(settings, vexa: VexaClient, provider: NotesProvider, sinks: list[NotesSink], store: Store, now=datetime.now(timezone.utc))`:
  - `process_meeting(meeting_id: int, force=False) -> str` (returns final status). Flow per spec §7.4 b–f: settle wait (status `pending_settle` if `end_time` < 120 s ago), skip if `word_count(completed) < min_words`, provider, sinks; outputs dict `{sink.name: url}`; on retry only sinks missing from outputs run; failures: attempts+1, backoff `60 * 2**attempts` s, `failed` after 3 attempts (no more automatic retries).
  - `tick() -> None`: first run (no `installed_at` meta) records `installed_at` and ignores meetings whose `end_time` < installed_at unless `backfill=True`; iterates `iter_completed_meetings(since=now - lookback_days)`; processes eligible ones.
  - `run_forever(stop: threading.Event)` sleeps `poll_interval` between ticks; exceptions in a tick are logged, loop continues.

- [ ] Tests (fakes for vexa/provider/sinks, tmp sqlite): `test_processes_completed_meeting_end_to_end`, `test_idempotent_second_tick_does_nothing`, `test_skips_short_transcript` (no provider call), `test_waits_for_settle`, `test_partial_sink_failure_retries_only_failed_sink`, `test_gives_up_after_3_attempts`, `test_first_run_ignores_old_meetings_unless_backfill`, `test_provider_error_marks_failed_with_message`.
- [ ] Implement, pass, commit `feat: state store and worker`.

### Task 7: CLI + setup wizard + doctor/status

**Files:** Create `src/meetnotes/cli.py`, `src/meetnotes/wizard.py`, `tests/test_cli.py`.

**Interfaces:** `cli.main(argv: list[str]|None=None) -> int`; subcommands `setup [--env-file .env] [--non-interactive]`, `run [--backfill]`, `process MEETING_ID [--force]`, `status`, `doctor`. `wizard.run_setup(env_file: Path, ask: Callable[[str, str|None, bool], str], session=None) -> dict[str,str]` (ask(prompt, default, secret)); steps per spec §7.7; validates each key (Vexa `ping`, Anthropic `POST /v1/messages` with `max_tokens:1`, Notion `check_access` / `create_database`); reuses calendar with same `ics_url`; writes `.env` 0600; prints calendar-import result and next step. `--non-interactive` reads all values from env and fails listing missing ones. `doctor` prints ✓/✗ lines and returns non-zero if any ✗. `status` prints a plain table from `Store.recent()`.

- [ ] Tests: `test_wizard_writes_env_with_0600` (scripted `ask`, FakeSession), `test_wizard_reuses_existing_calendar`, `test_wizard_rejects_bad_vexa_key_and_reasks`, `test_doctor_nonzero_on_missing_key`, `test_status_prints_rows`, `test_cli_help_lists_commands`.
- [ ] Implement, pass, commit `feat: cli and setup wizard`.

### Task 8: Packaging, Docker, installer, docs, CI

**Files:** Create `Dockerfile` (python:3.12-slim, non-root user, `/data` volume, `ENTRYPOINT ["meetnotes"]`, `CMD ["run"]`), `docker-compose.yml` (service `meetnotes`, `env_file: .env`, volume `./data:/data`, `MEETNOTES_DB_PATH=/data/meetnotes.db`, `MEETNOTES_MARKDOWN_DIR=/data/notes`, commented `network_mode: host` with explanation), `.env.example`, `scripts/install-vexa.sh` (spec §7.9; `set -euo pipefail`; `VEXA_REF` default pinned tag; Groq/CPU/hosted-token choice; `openssl rand -hex 32` secrets; idempotent clone), `README.md` (what it is, 10-minute quickstart with hosted Vexa, bot-calendar walkthrough incl. "Add invitations: From everyone" + Secret iCal address + Workspace admin caveat, self-host section, config table, privacy/consent note, roadmap: more providers/sinks, webhook), `docs/google-calendar.md`, `.github/workflows/ci.yml` (ruff + pytest on 3.11–3.13; docker build).

- [ ] `bash -n scripts/install-vexa.sh` passes; `shellcheck` if available.
- [ ] `ruff check .` and `pytest -q` pass.
- [ ] `python -m meetnotes --help` works.
- [ ] Commit `docs: readme, docker, installer, ci`.

## Self-review notes

Spec coverage: §7.2→Tasks 1–7, §7.3→T3, §7.4→T6, §7.5→T4, §7.6→T5, §7.7–7.8→T7, §7.9–7.10→T8/T1, §7.11→all. Anti-goals: secrets/0600 T1/T7; consent T8 README + default bot name T1; no double processing T6.
