"""`meetnotes setup`: an interactive (or env-driven) wizard that validates keys and writes .env."""

from __future__ import annotations

import os
import re
import secrets
from collections.abc import Callable, Mapping
from pathlib import Path

from meetnotes.config import (
    DEFAULT_BOT_NAME,
    DEFAULT_MODEL,
    DEFAULT_TRANSCRIPTION_URL,
    HOSTED_VEXA_URL,
    MODES,
    PROVIDERS,
    SELF_HOSTED_VEXA_URL,
    SINKS,
    load_env_file,
    write_env_file,
)
from meetnotes.http import DEFAULT_TIMEOUT, error_detail, new_session
from meetnotes.sinks.base import SinkError
from meetnotes.sinks.notion import Database, create_database, resolve_database
from meetnotes.transcription import TranscriptionClient, TranscriptionError
from meetnotes.vexa import VexaClient, VexaError

Ask = Callable[[str, "str | None", bool], str]
MAX_TRIES = 3
ANTHROPIC_MODELS_URL = "https://api.anthropic.com/v1/models/"
# Settings for `meetnotes record` kept as they are when setup runs again (the local stack's
# transcription ones are written by scripts/setup-local.sh).
RECORDING_KEYS = (
    "MEETNOTES_TRANSCRIPTION_URL", "MEETNOTES_TRANSCRIPTION_MODEL", "MEETNOTES_INGEST_PORT",
    "MEETNOTES_INGEST_URL", "MEETNOTES_SPEAKER_NAME", "MEETNOTES_RECORD_IDLE_MINUTES",
    "MEETNOTES_RECORDINGS_DIR", "MEETNOTES_MIC_DEVICE", "MEETNOTES_SYSTEM_DEVICE",
)

CALENDAR_NAME = "meetnotes bot calendar"

MODE_HELP = """
What should meetnotes take notes of?
  bot     meetings a bot joins: invite its email to a Google Meet, Zoom or Teams meeting
          (needs Vexa, hosted or your own, and a Google account for the bot)
  record  calls you record on your own computer with `meetnotes record` (microphone and
          system audio; no bot, no Vexa; needs a Groq API key or a Whisper server)
  both    either, as you choose for each meeting
"""

CALENDAR_HELP = """
Bot calendar
------------
The bot joins only the meetings it is invited to. To set that up:

  1. Create a Google account for the bot (for example acme.notes@gmail.com).
  2. In that account's Google Calendar: Settings > General > Event settings >
     "Add invitations to my calendar" > "From everyone", so invitations show up
     without anyone accepting them.
  3. Settings > (the bot's calendar) > Integrate calendar > copy the
     "Secret address in iCal format". On Google Workspace accounts this field only
     appears if the admin allows external sharing of calendars.

From now on, invite the bot's email to any event with a Meet, Zoom or Teams link.
Tell participants the meeting is being recorded.
"""


class SetupError(Exception):
    """Setup cannot continue (invalid or missing values)."""


def notion_id(value: str) -> str:
    """Accept a Notion page/database URL or id and return the 32-hex id.

    Only the URL path counts: `?v=` is the id of a view of the table and `?p=`/`#` that of a
    page open on top of it, neither of which is the table itself.
    """
    value = value.strip()
    path = re.split(r"[?#]", value, maxsplit=1)[0]
    match = re.findall(r"[0-9a-fA-F]{32}", path.replace("-", ""))
    return match[-1] if match else value


def check_anthropic_key(api_key: str, model: str, session) -> None:
    """Validate the key (and model name) without spending tokens."""
    resp = session.get(
        f"{ANTHROPIC_MODELS_URL}{model}",
        headers={"x-api-key": api_key, "anthropic-version": "2023-06-01"},
        timeout=DEFAULT_TIMEOUT,
    )
    if resp.status_code == 404:
        raise SetupError(f"Model '{model}' was not found for this API key.")
    if not 200 <= resp.status_code < 300:
        raise SetupError(f"Anthropic API key rejected ({resp.status_code}): {error_detail(resp)}")


class _Wizard:
    def __init__(self, env_file: Path, ask: Ask | None, session, out, env: Mapping | None,
                 local: bool = False):
        self.env_file = Path(env_file)
        self.local = local  # all-local Docker stack: Vexa and Claude are set up by the script
        self.ask_fn = ask
        self.session = session or new_session()
        self.out = out
        self.interactive = ask is not None
        existing = load_env_file(self.env_file)
        source = os.environ if env is None else env
        self.env = {**existing, **{k: v for k, v in source.items() if v}}
        self.values: dict[str, str] = {}
        self.missing: list[str] = []

    def ask(self, key: str | None, prompt: str, default: str | None = None,
            secret: bool = False, required: bool = True) -> str:
        current = self.env.get(key) if key else None
        if not self.interactive:
            value = current or default or ""
            if required and not value and key:
                self.missing.append(key)
            return value
        shown_default = current if (current and not secret) else default
        if secret and current:
            prompt = f"{prompt} (Enter to keep the current one)"
        answer = (self.ask_fn(prompt, shown_default, secret) or "").strip()
        return answer or (current if secret else "") or shown_default or ""

    def retry(self, key: str, prompt: str, check: Callable[[str], None], **kw) -> str:
        """Ask for a value and validate it; re-ask on failure (interactive only)."""
        for _ in range(MAX_TRIES if self.interactive else 1):
            value = self.ask(key, prompt, **kw)
            if not value:
                if self.interactive:
                    self.out("  A value is required.")
                    continue
                return ""
            try:
                check(value)
                self.out("  ✓ OK")
                return value
            except (VexaError, SinkError, SetupError) as exc:
                self.out(f"  ✗ {exc}")
            except Exception as exc:  # network errors
                self.out(f"  ✗ {exc}")
            if not self.interactive:
                raise SetupError(f"{key} is not valid.")
            # forget a stored value that failed so the next prompt has no "keep" option
            self.env.pop(key, None)
        raise SetupError(f"Giving up on {key} after {MAX_TRIES} tries.")

    # -- steps ------------------------------------------------------------------------

    def vexa(self) -> VexaClient | None:
        self.out("\nVexa\n----")
        current_url = self.env.get("VEXA_BASE_URL")
        if self.local:
            return self._local_vexa(current_url or SELF_HOSTED_VEXA_URL)
        if self.interactive:
            mode_default = (
                "self-hosted" if current_url and current_url != HOSTED_VEXA_URL else "hosted"
            )
            mode = self.ask(None, "Vexa: hosted or self-hosted?", mode_default).lower()
            url_default = SELF_HOSTED_VEXA_URL if mode.startswith("self") else HOSTED_VEXA_URL
            if current_url and current_url not in (HOSTED_VEXA_URL, SELF_HOSTED_VEXA_URL):
                url_default = current_url
            url = (self.ask_fn("Vexa API URL", url_default, False) or "").strip() or url_default
        else:
            url = current_url or HOSTED_VEXA_URL
        url = url.rstrip("/")
        self.values["VEXA_BASE_URL"] = url
        key = self.retry("VEXA_API_KEY", "Vexa API key",
                         lambda k: VexaClient(url, k, session=self.session).ping(), secret=True)
        if not key:
            return None
        self.values["VEXA_API_KEY"] = key
        return VexaClient(url, key, session=self.session)

    def _local_vexa(self, url: str) -> VexaClient:
        """The local stack's Vexa: URL and key come from the setup script, never asked."""
        key = self.env.get("VEXA_API_KEY")
        if not key:
            raise SetupError("VEXA_API_KEY is not set; run scripts/setup-local.sh.")
        url = url.rstrip("/")
        client = VexaClient(url, key, session=self.session)
        try:
            client.ping()
        except VexaError as exc:
            raise SetupError(f"Cannot use the local Vexa at {url}: {exc}") from exc
        self.out(f"  ✓ Using the local Vexa at {url}")
        self.values["VEXA_BASE_URL"] = url
        self.values["VEXA_API_KEY"] = key
        return client

    def calendar(self, vexa: VexaClient | None) -> None:
        self.out(CALENDAR_HELP)
        ics = self.ask("MEETNOTES_ICS_URL", "Bot calendar secret iCal address (.ics URL, "
                       "empty to skip)", required=False)
        bot_name = self.ask("MEETNOTES_BOT_NAME", "Bot name shown in meetings",
                            DEFAULT_BOT_NAME, required=False)
        if not ics:
            self.out("  Skipped. The bot will not join meetings until a calendar is "
                     "registered (run `meetnotes setup` again).")
            return
        if vexa is None:
            return
        # Vexa does not return the iCal address (it masks it), so a calendar from an earlier
        # setup is found by its name; it then gets this run's address and bot name.
        ours = [c for c in vexa.list_calendars()
                if c.get("ics_url") == ics or c.get("name") == CALENDAR_NAME]
        if ours:
            cal_id = ours[0].get("id")
            vexa.update_calendar(cal_id, ics_url=ics, bot_name=bot_name, auto_join=True,
                                 enabled=True)
            self.out(f"  ✓ Calendar already registered in Vexa (id {cal_id}); updated.")
            if len(ours) > 1:
                extra = ", ".join(str(c.get("id")) for c in ours[1:])
                self.out(f"  ! {len(ours) - 1} more copies of it are registered (from earlier "
                         f"setups): {extra}. Remove them with "
                         "`curl -X DELETE -H \"X-API-Key: $VEXA_API_KEY\" "
                         "$VEXA_BASE_URL/user/calendars/<id>`.")
        else:
            cal = vexa.add_calendar(CALENDAR_NAME, ics, bot_name)
            cal_id = cal.get("id")
            self.out(f"  ✓ Calendar registered in Vexa (id {cal_id}).")
        if cal_id is None:
            return
        vexa.sync_calendar(cal_id)
        status = vexa.calendar_sync_status(cal_id)
        count = next((status[k] for k in ("events_imported", "imported", "event_count",
                                          "events") if k in status), None)
        if isinstance(count, list):
            count = len(count)
        if count is not None:
            self.out(f"  ✓ Calendar synced: {count} upcoming event(s) imported.")
        else:
            self.out(f"  Calendar sync requested ({status or 'no status yet'}).")

    def provider(self) -> None:
        self.out("\nClaude\n------")
        if self.local:  # chosen by scripts/setup-local.sh: subscription unless told otherwise
            provider = (self.env.get("MEETNOTES_PROVIDER") or "claude-cli").lower()
        else:
            provider = self.ask("MEETNOTES_PROVIDER",
                                f"Provider ({' or '.join(PROVIDERS)})", "anthropic").lower()
        if provider not in PROVIDERS:
            raise SetupError(f"Unknown provider '{provider}'.")
        self.values["MEETNOTES_PROVIDER"] = provider
        model = self.ask("MEETNOTES_MODEL", "Model", DEFAULT_MODEL)
        self.values["MEETNOTES_MODEL"] = model
        if provider == "anthropic":
            key = self.retry("ANTHROPIC_API_KEY", "Anthropic API key",
                             lambda k: check_anthropic_key(k, model, self.session), secret=True)
            if key:
                self.values["ANTHROPIC_API_KEY"] = key
        elif self.local:
            self.out("  Claude uses the login stored in this container (your subscription).")
        else:
            self.out("  claude-cli uses your local `claude` login. Personal use only.")

    def outputs(self) -> None:
        self.out("\nOutputs\n-------")
        raw = self.ask("MEETNOTES_SINKS", "Outputs (notion, markdown or notion,markdown)",
                       "markdown")
        sinks = [s.strip().lower() for s in raw.split(",") if s.strip()]
        unknown = [s for s in sinks if s not in SINKS]
        if unknown or not sinks:
            raise SetupError(f"Unknown output(s): {', '.join(unknown) or raw!r}.")
        self.values["MEETNOTES_SINKS"] = ",".join(sinks)
        if "notion" in sinks:
            self.notion()
        if "markdown" in sinks and self.local:
            self.out("  Markdown notes go to ./data/notes.")
        elif "markdown" in sinks:
            folder = self.ask("MEETNOTES_MARKDOWN_DIR", "Markdown folder", "./notes")
            self.values["MEETNOTES_MARKDOWN_DIR"] = folder

    def mode(self) -> str:
        if self.local:  # chosen by scripts/setup-local.sh, which starts the services for it
            mode = (self.env.get("MEETNOTES_MODE") or "bot").lower()
        else:
            if self.interactive:
                self.out(MODE_HELP)
            mode = self.ask("MEETNOTES_MODE", f"Mode ({', '.join(MODES)})", "bot").lower()
        if mode not in MODES:
            raise SetupError(f"Unknown mode '{mode}' (choose one of: {', '.join(MODES)}).")
        self.values["MEETNOTES_MODE"] = mode
        return mode

    def recording(self) -> None:
        """`meetnotes record`: a token for the ingest endpoint, and transcription."""
        self.out("\nRecording from your computer (meetnotes record)\n"
                 "------------------------------------------------")
        self.values["MEETNOTES_INGEST_TOKEN"] = (self.env.get("MEETNOTES_INGEST_TOKEN")
                                                 or secrets.token_hex(32))
        for key in RECORDING_KEYS:
            if self.env.get(key):
                self.values[key] = self.env[key]
        token = self.env.get("MEETNOTES_TRANSCRIPTION_TOKEN")
        url = self.env.get("MEETNOTES_TRANSCRIPTION_URL") or DEFAULT_TRANSCRIPTION_URL
        if self.local or url != DEFAULT_TRANSCRIPTION_URL:
            if token:
                self.values["MEETNOTES_TRANSCRIPTION_TOKEN"] = token
            self.out("  ✓ Recordings are transcribed with " + url)
            return
        self.out("  Recordings are transcribed with Groq: free tier or about $0.04 per hour "
                 "(https://console.groq.com/keys).")
        key = self.retry("MEETNOTES_TRANSCRIPTION_TOKEN", "Groq API key",
                         lambda k: self._check_transcription(url, k), secret=True)
        if key:
            self.values["MEETNOTES_TRANSCRIPTION_TOKEN"] = key

    def _check_transcription(self, url: str, key: str) -> None:
        try:
            TranscriptionClient(url, key, "", session=self.session).check()
        except TranscriptionError as exc:
            raise SetupError(str(exc)) from exc

    def notion_table(self, token: str) -> Database | None:
        """Ask for an existing table (or a page holding one); None means create a new one."""
        prompt = ("Link to your Notion table, or to the page that contains it "
                  "(empty to create a new database)")
        for _ in range(MAX_TRIES if self.interactive else 1):
            value = self.ask("NOTION_DATABASE_ID", prompt, required=False)
            if not value:
                return None
            try:
                return resolve_database(token, notion_id(value), session=self.session)
            except SinkError as exc:
                self.out(f"  ✗ {exc}")
            if not self.interactive:
                raise SetupError("NOTION_DATABASE_ID is not valid.")
            self.env.pop("NOTION_DATABASE_ID", None)
        raise SetupError(f"Giving up on NOTION_DATABASE_ID after {MAX_TRIES} tries.")

    def notion(self) -> None:
        self.out("  Create an internal integration at https://www.notion.so/my-integrations, "
                 "then share a page (or an existing database) with it.")
        token = self.retry("NOTION_TOKEN", "Notion integration token", lambda t: None,
                           secret=True)
        if not token:
            return
        self.values["NOTION_TOKEN"] = token
        database = self.notion_table(token)
        if database:
            self.values["NOTION_DATABASE_ID"] = database.id
            self.out(f"  ✓ Notes go to \"{database.title}\", one row per meeting. Columns "
                     f"filled: {', '.join(database.filled_columns()) or 'none'}; whatever "
                     "has no column goes at the top of the page.")
            if database.column("Attendees") and database.column("Attendees")[1] == "people":
                self.out("    Attendees are linked to Notion users by name or email: enable "
                         "'Read user information including email addresses' in the "
                         "integration's capabilities.")
            return
        parent = self.ask("NOTION_PARENT_PAGE_ID",
                          "Notion parent page URL or id (shared with the integration)")
        if not parent:
            if not self.interactive:
                self.missing.remove("NOTION_PARENT_PAGE_ID")
                self.missing.append("NOTION_DATABASE_ID or NOTION_PARENT_PAGE_ID")
            return
        try:
            db_id = create_database(token, notion_id(parent), session=self.session)
        except SinkError as exc:
            raise SetupError(f"Could not create the Notion database: {exc}") from exc
        self.out(f"  ✓ Created the \"Meeting Notes\" database ({db_id}).")
        self.values["NOTION_DATABASE_ID"] = db_id

    def run(self) -> dict[str, str]:
        self.out("meetnotes setup — answers are saved to " + str(self.env_file))
        if not self.interactive:
            self._precheck()
        mode = self.mode()
        if mode in ("bot", "both"):
            vexa = self.vexa()
            self.calendar(vexa)
        self.provider()
        self.outputs()
        if mode in ("record", "both"):
            self.recording()
        if self.missing:
            raise SetupError("Missing values: " + ", ".join(dict.fromkeys(self.missing)))
        for key in ("MEETNOTES_NOTES_LANGUAGE", "MEETNOTES_PROMPT_FILE", "MEETNOTES_DB_PATH",
                    "MEETNOTES_POLL_INTERVAL", "MEETNOTES_MIN_WORDS", "MEETNOTES_LOOKBACK_DAYS",
                    "LOG_LEVEL", "COMPOSE_FILE", "COMPOSE_PROFILES"):
            if self.env.get(key):
                self.values.setdefault(key, self.env[key])
        write_env_file(self.env_file, self.values)
        self.out(f"\n✓ Saved {self.env_file} (readable only by you).")
        self.out("Next: `docker compose up -d` (Docker) or `meetnotes run`.")
        if self.values.get("MEETNOTES_MODE") in ("record", "both"):
            self.out("To record a call from this computer: pipx install 'meetnotes[record]', "
                     "then `meetnotes record` (see the README).")
        self.out("Check everything at any time with `meetnotes doctor`.")
        return self.values

    def _precheck(self) -> None:
        """Non-interactive: report every missing value before calling any API."""
        missing = []
        mode = (self.env.get("MEETNOTES_MODE") or "bot").lower()
        if mode in ("bot", "both") and not self.env.get("VEXA_API_KEY"):
            missing.append("VEXA_API_KEY")
        if mode in ("record", "both") and not self.local \
                and not self.env.get("MEETNOTES_TRANSCRIPTION_TOKEN") \
                and (self.env.get("MEETNOTES_TRANSCRIPTION_URL")
                     or DEFAULT_TRANSCRIPTION_URL) == DEFAULT_TRANSCRIPTION_URL:
            missing.append("MEETNOTES_TRANSCRIPTION_TOKEN")
        default_provider = "claude-cli" if self.local else "anthropic"
        if self.env.get("MEETNOTES_PROVIDER", default_provider) == "anthropic" \
                and not self.env.get("ANTHROPIC_API_KEY"):
            missing.append("ANTHROPIC_API_KEY")
        sinks = [s.strip().lower() for s in self.env.get("MEETNOTES_SINKS", "markdown").split(",")]
        if "notion" in sinks:
            if not self.env.get("NOTION_TOKEN"):
                missing.append("NOTION_TOKEN")
            if not (self.env.get("NOTION_DATABASE_ID") or self.env.get("NOTION_PARENT_PAGE_ID")):
                missing.append("NOTION_DATABASE_ID or NOTION_PARENT_PAGE_ID")
        if missing:
            raise SetupError("Missing values: " + ", ".join(missing))


def run_setup(env_file: Path, ask: Ask | None, session=None, out=print,
              env: Mapping[str, str] | None = None, local: bool = False) -> dict[str, str]:
    """Run the setup wizard. `ask=None` means non-interactive: values come from `env`
    (default: the process environment) and the existing env file. `local=True` is the
    all-local Docker stack, where Vexa and Claude come from scripts/setup-local.sh."""
    return _Wizard(env_file, ask, session, out, env, local).run()
