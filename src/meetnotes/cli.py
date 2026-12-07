"""Command line interface: setup, run, process, status, doctor, record, stop."""

from __future__ import annotations

import argparse
import getpass
import logging
import shutil
import signal
import sys
import threading
from pathlib import Path

from meetnotes import __version__
from meetnotes.config import Settings

log = logging.getLogger("meetnotes")


def _ask(prompt: str, default: str | None, secret: bool) -> str:
    suffix = f" [{default}]" if default else ""
    if secret:
        return getpass.getpass(f"{prompt}: ")
    return input(f"{prompt}{suffix}: ")


def _settings(args) -> Settings:
    return Settings.from_env(env_file=Path(args.env_file))


def _setup_logging(level: str) -> None:
    logging.basicConfig(
        level=getattr(logging, level.upper(), logging.INFO),
        format="%(asctime)s %(levelname)s %(name)s: %(message)s",
    )


def _build_worker(settings: Settings, backfill: bool = False):
    from meetnotes.providers import get_provider
    from meetnotes.sinks import get_sinks
    from meetnotes.store import Store
    from meetnotes.vexa import VexaClient
    from meetnotes.worker import Worker

    vexa = (VexaClient(settings.vexa_base_url, settings.vexa_api_key or "")
            if settings.bot_enabled else None)
    return Worker(settings, vexa, get_provider(settings), get_sinks(settings),
                  Store(settings.db_path), backfill=backfill, local=_local_sessions(settings))


def _local_sessions(settings: Settings):
    """Local recordings, when they are enabled (MEETNOTES_MODE record or both)."""
    if not (settings.record_enabled and settings.ingest_token):
        return None
    from meetnotes.local_sessions import LocalSessions

    return LocalSessions(settings.db_path, settings.recordings_path,
                         settings.record_idle_minutes)


def _start_ingest(settings: Settings, sessions):
    from meetnotes.ingest import IngestServer, IngestService
    from meetnotes.transcription import TranscriptionClient

    transcriber = TranscriptionClient(settings.transcription_url,
                                      settings.transcription_token,
                                      settings.transcription_model)
    service = IngestService(sessions, settings.ingest_token, transcriber)
    return IngestServer(service, port=settings.ingest_port).start()


def _check_config(settings: Settings) -> bool:
    problems = settings.validate_for_run()
    for p in problems:
        print(f"Configuration error: {p}", file=sys.stderr)
    if problems:
        print("Run `meetnotes setup` or edit your .env file.", file=sys.stderr)
    return not problems


def cmd_setup(args) -> int:
    from meetnotes.wizard import SetupError, run_setup

    try:
        run_setup(Path(args.env_file), None if args.non_interactive else _ask,
                  local=args.local)
    except SetupError as exc:
        print(f"Setup failed: {exc}", file=sys.stderr)
        return 1
    except (KeyboardInterrupt, EOFError):
        print("\nSetup cancelled; nothing was saved.", file=sys.stderr)
        return 130
    return 0


def cmd_run(args) -> int:
    settings = _settings(args)
    _setup_logging(settings.log_level)
    if not _check_config(settings):
        return 2
    worker = _build_worker(settings, backfill=args.backfill)
    ingest = None
    if worker.local is not None:
        try:
            ingest = _start_ingest(settings, worker.local)
        except OSError as exc:
            log.error("Cannot start the recording endpoint on port %s: %s",
                      settings.ingest_port, exc)
            return 1
    stop = threading.Event()

    def _stop(signum, _frame):
        log.info("Received signal %s, stopping.", signum)
        stop.set()

    signal.signal(signal.SIGTERM, _stop)
    signal.signal(signal.SIGINT, _stop)
    worker.run_forever(stop)
    if ingest is not None:
        ingest.stop()
    return 0


def _meeting_label(text: str) -> tuple[int, str] | None:
    """`42` -> (42, "vexa"), `local:7` -> (7, "local"); None if it is neither."""
    from meetnotes.store import SOURCES
    from meetnotes.worker import parse_label

    try:
        meeting_id, source = parse_label(text)
    except ValueError:
        return None
    return (meeting_id, source) if source in SOURCES and meeting_id >= 0 else None


def cmd_process(args) -> int:
    parsed = _meeting_label(args.meeting_label)
    if parsed is None:
        print(f"'{args.meeting_label}' is not a meeting id: use a Vexa id like 42, or local:7 "
              "for a recording (see `meetnotes status`).", file=sys.stderr)
        return 2
    meeting_id, source = parsed
    settings = _settings(args)
    _setup_logging(settings.log_level)
    if not _check_config(settings):
        return 2
    worker = _build_worker(settings)
    status = worker.process_meeting(meeting_id, force=args.force, source=source)
    row = worker.store.get(meeting_id, source=source) or {}
    print(f"Meeting {args.meeting_label}: {status}")
    for name, where in (row.get("outputs") or {}).items():
        print(f"  {name}: {where}")
    if row.get("error"):
        print(f"  error: {row['error']}")
    if row.get("warning"):
        print(f"  warning: {row['warning']}")
    return 0 if status in ("done", "skipped") else 1


def _cut(text, width: int) -> str:
    text = " ".join(str(text or "").split())
    return text if len(text) <= width else text[: width - 1] + "…"


def cmd_status(args) -> int:
    from meetnotes.store import Store

    settings = _settings(args)
    if not Path(settings.db_path).exists():
        print("No meetings processed yet.")
        return 0
    rows = Store(settings.db_path).recent(args.limit)
    if not rows:
        print("No meetings processed yet.")
        return 0
    from meetnotes.worker import label as meeting_label

    header = f"{'MEETING':>8}  {'STATUS':<14} {'TRIES':>5}  {'UPDATED':<19}  OUTPUTS / ERROR"
    print(header)
    for r in rows:
        detail = ", ".join(f"{k}: {v}" for k, v in r["outputs"].items())
        for label, key in (("ERROR", "error"), ("WARNING", "warning")):
            if r.get(key):
                detail = f"{detail}  {label}: {r[key]}" if detail else f"{label}: {r[key]}"
        name = meeting_label(r["meeting_id"], r["source"])
        print(f"{name:>8}  {r['status']:<14} {r['attempts']:>5}  "
              f"{r['updated_at'][:19]:<19}  {_cut(detail, 120)}")
    return 0


def doctor(settings: Settings, session=None, out=print) -> int:
    from meetnotes.sinks.base import SinkError
    from meetnotes.sinks.notion import check_access
    from meetnotes.vexa import VexaClient, VexaError
    from meetnotes.wizard import check_anthropic_key

    failures = 0

    def ok(msg):
        out(f"✓ {msg}")

    def bad(msg, fix=None):
        nonlocal failures
        failures += 1
        out(f"✗ {msg}" + (f"\n    fix: {fix}" if fix else ""))

    problems = settings.validate_for_run()
    for p in problems:
        bad(p, "run `meetnotes setup` or edit .env")
    if not problems:
        ok("Configuration is complete")

    if not settings.bot_enabled:
        out("· The meeting bot is off (MEETNOTES_MODE=record)")
    elif settings.vexa_api_key:
        vexa = VexaClient(settings.vexa_base_url, settings.vexa_api_key, session=session)
        try:
            vexa.ping()
            ok(f"Vexa reachable at {settings.vexa_base_url}")
            calendars = vexa.list_calendars()
            if not calendars:
                bad("No calendar registered in Vexa; the bot will not join meetings",
                    "run `meetnotes setup` and paste the bot calendar's secret iCal address")
            for cal in calendars:
                status = vexa.calendar_sync_status(cal.get("id"))
                ok(f"Calendar {cal.get('id')} ({cal.get('name', '')}): {_cut(status, 100)}")
        except VexaError as exc:
            bad(f"Vexa: {exc}", "check VEXA_BASE_URL and VEXA_API_KEY")

    if settings.provider == "anthropic" and settings.anthropic_api_key:
        from meetnotes.http import new_session

        try:
            check_anthropic_key(settings.anthropic_api_key, settings.model,
                                session or new_session())
            ok(f"Anthropic API key works with model {settings.model}")
        except Exception as exc:
            bad(f"Anthropic: {exc}", "check ANTHROPIC_API_KEY and MEETNOTES_MODEL")
    elif settings.provider == "claude-cli":
        if shutil.which("claude"):
            from meetnotes.providers import claude_cli
            from meetnotes.providers.base import ProviderError

            try:
                claude_cli.check_login()
                ok("Claude Code is logged in and answers")
            except ProviderError as exc:
                bad(f"Claude: {exc}")
        else:
            bad("`claude` command not found", "install Claude Code or use the anthropic provider")

    if "notion" in settings.sinks and settings.notion_token and settings.notion_database_id:
        try:
            check_access(settings.notion_token, settings.notion_database_id, session=session)
            ok("Notion database is accessible")
        except SinkError as exc:
            bad(f"Notion: {exc}", "share the database with your integration")
    if "markdown" in settings.sinks:
        folder = Path(settings.markdown_dir)
        try:
            folder.mkdir(parents=True, exist_ok=True)
            probe = folder / ".meetnotes-write-test"
            probe.write_text("ok")
            probe.unlink()
            ok(f"Markdown folder {folder} is writable")
        except OSError as exc:
            bad(f"Markdown folder {folder}: {exc}", "fix permissions or MEETNOTES_MARKDOWN_DIR")

    if settings.record_enabled and settings.ingest_token:
        from meetnotes.transcription import TranscriptionClient, TranscriptionError

        try:
            TranscriptionClient(settings.transcription_url, settings.transcription_token,
                                settings.transcription_model, session=session).check()
            ok(f"Transcription for recordings works ({settings.transcription_url})")
        except TranscriptionError as exc:
            bad(f"Transcription for recordings: {exc}",
                "check MEETNOTES_TRANSCRIPTION_URL and MEETNOTES_TRANSCRIPTION_TOKEN")
        _check_recording_endpoint(settings, session, ok, bad,
                                  lambda msg: out(f"· {msg}"), required=False)
    elif not settings.record_enabled:
        out("· Recording from your computer is off (MEETNOTES_MODE=bot)")
    return 1 if failures else 0


def _check_recording_endpoint(settings: Settings, session, ok, bad, info,
                              required: bool) -> None:
    from meetnotes.recorder import IngestClient, IngestError

    try:
        IngestClient(settings.ingest_url, settings.ingest_token, session=session).ping()
        ok(f"Recording endpoint answers at {settings.ingest_url}")
    except IngestError as exc:
        if exc.status == 401:
            bad(f"Recording endpoint at {settings.ingest_url} refuses the token",
                "use the same MEETNOTES_INGEST_TOKEN as the meetnotes container's .env")
        elif required:
            bad(f"Recording endpoint: {exc}",
                "start meetnotes (docker compose up -d), or set MEETNOTES_INGEST_URL")
        else:
            info(f"Recording endpoint not reachable at {settings.ingest_url} (expected when "
                 "doctor runs outside the running container)")


def doctor_record(settings: Settings, session=None, out=print, devices=None) -> int:
    """Checks for `meetnotes record` on this computer: endpoint, token and audio devices."""
    failures = 0

    def ok(msg):
        out(f"✓ {msg}")

    def bad(msg, fix=None):
        nonlocal failures
        failures += 1
        out(f"✗ {msg}" + (f"\n    fix: {fix}" if fix else ""))

    if not settings.record_enabled:
        bad("Recording is off (MEETNOTES_MODE=bot)",
            "run `meetnotes setup` (or scripts/setup-local.sh) and choose record or both")
    elif not settings.ingest_token:
        bad("MEETNOTES_INGEST_TOKEN is not set",
            "run from the folder with meetnotes' .env (or pass --env-file), or set it")
    else:
        _check_recording_endpoint(settings, session, ok, bad, out, required=True)
    if devices is None:
        from meetnotes.audio_devices import describe as devices
    try:
        names = devices(settings.mic_device, settings.system_device)
        ok(f"Microphone: {names['mic']}")
        ok(f"System audio: {names['system']}")
    except Exception as exc:  # noqa: BLE001 - DeviceError, or the sound system failing
        bad(str(exc), "see the README, \"Record from your computer (no bot)\"")
    return 1 if failures else 0


def cmd_doctor(args) -> int:
    if args.record:
        return doctor_record(_settings(args))
    return doctor(_settings(args))


def cmd_record(args) -> int:
    from meetnotes import recorder as rec

    settings = _settings(args)
    logging.basicConfig(level=logging.WARNING, format="%(levelname)s %(name)s: %(message)s")
    url = args.server or settings.ingest_url
    if not settings.record_enabled:
        print("Recording is off (MEETNOTES_MODE=bot). Run setup again and choose record or "
              "both.", file=sys.stderr)
        return 2
    if not settings.ingest_token:
        print("MEETNOTES_INGEST_TOKEN is not set. Run this from the folder with meetnotes' "
              ".env (or pass --env-file PATH), or set the variable.", file=sys.stderr)
        return 2
    client = rec.IngestClient(url, settings.ingest_token)
    spool = rec.Spool(rec.state_dir() / "spool")
    uploader = rec.Uploader(client, spool)
    try:
        if args.flush:
            return _report_upload(uploader.drain(rec.FINISH_TIMEOUT_SECONDS), spool)
        try:
            client.ping()
        except rec.IngestError as exc:
            if exc.fatal:
                raise
            print(f"! {exc}. Recording anyway: the audio is kept on disk until meetnotes "
                  "answers.")
    except rec.IngestError as exc:
        print(f"Cannot use the recording endpoint: {exc}", file=sys.stderr)
        print("Check MEETNOTES_INGEST_TOKEN matches the container's .env.", file=sys.stderr)
        return 2

    from meetnotes.audio_devices import DeviceError, open_sources

    try:
        sources = open_sources(settings.mic_device, settings.system_device)
    except DeviceError as exc:
        print(f"Cannot record: {exc}", file=sys.stderr)
        return 2

    info = rec.new_session_info(args.title, args.language, settings.speaker_name)
    stop = threading.Event()
    interrupted = []

    def _stop(signum, _frame):
        if interrupted:  # a second Ctrl+C: stop waiting for the upload
            raise KeyboardInterrupt
        interrupted.append(signum)
        print("\nStopping; sending the last audio...")
        stop.set()

    signal.signal(signal.SIGINT, _stop)
    if hasattr(signal, "SIGTERM"):
        signal.signal(signal.SIGTERM, _stop)
    rec.stop_file().unlink(missing_ok=True)
    rec.running_file().parent.mkdir(parents=True, exist_ok=True)
    rec.running_file().write_text(info["id"])
    print(f"● Recording. Microphone: {sources['mic'].device.name} (as "
          f"{settings.speaker_name}); system audio: {sources['system'].device.name}.")
    print("  No bot joins this call: tell the other participants you are recording.")
    print("  Stop with Ctrl+C, or `meetnotes stop` in another terminal.")
    try:
        status = rec.Recorder(client, sources, spool, info, stop=stop).run(
            should_stop=rec.stop_file().exists)
    except KeyboardInterrupt:
        print(f"Upload interrupted; the audio is kept in {spool.root}. Send it later with "
              "`meetnotes record --flush`.")
        return 130
    except rec.IngestError as exc:
        print(f"The recording endpoint refused the audio: {exc}. It is kept in "
              f"{spool.root}; send it with `meetnotes record --flush`.", file=sys.stderr)
        return 1
    finally:
        rec.running_file().unlink(missing_ok=True)
        rec.stop_file().unlink(missing_ok=True)
    return _report_upload(status, spool)


def _report_upload(status, spool) -> int:
    if status.finished:
        names = ", ".join(status.finished)
        print(f"✓ Sent. Notes for {names} follow in a few minutes "
              "(see `meetnotes status`, or `docker compose exec meetnotes meetnotes status`).")
    if spool.sessions():
        print(f"! {status.waiting} chunks could not be sent yet ({status.error}). They are kept "
              f"in {spool.root}; send them with `meetnotes record --flush` once meetnotes "
              "is running.")
        return 1
    if not status.finished:
        print("Nothing to send.")
    return 0


def cmd_stop(args) -> int:
    from meetnotes.recorder import request_stop

    if request_stop():
        print("Asked the recording to stop; it finishes in a few seconds.")
        return 0
    print("No recording is running.", file=sys.stderr)
    return 1


def build_parser() -> argparse.ArgumentParser:
    common = argparse.ArgumentParser(add_help=False)
    common.add_argument("--env-file", default=".env", help="path to the .env file (default .env)")

    parser = argparse.ArgumentParser(
        prog="meetnotes",
        description="A meeting bot that writes your meeting notes: Vexa joins the call, "
                    "Claude writes the notes, Notion or Markdown stores them.",
    )
    parser.add_argument("--version", action="version", version=f"meetnotes {__version__}")
    sub = parser.add_subparsers(dest="command", metavar="COMMAND")

    p = sub.add_parser("setup", parents=[common], help="interactive setup; writes .env")
    p.add_argument("--non-interactive", action="store_true",
                   help="read every value from environment variables instead of asking")
    p.add_argument("--local", action="store_true",
                   help="for the all-local Docker stack (run by scripts/setup-local.sh)")
    p.set_defaults(func=cmd_setup)

    p = sub.add_parser("run", parents=[common], help="run the worker (what Docker runs)")
    p.add_argument("--backfill", action="store_true",
                   help="also process meetings that ended before the first run")
    p.set_defaults(func=cmd_run)

    p = sub.add_parser("process", parents=[common], help="(re)process one meeting")
    p.add_argument("meeting_label", metavar="MEETING",
                   help="Vexa meeting id (42), or local:ID for a `meetnotes record` recording")
    p.add_argument("--force", action="store_true",
                   help="process again even if done, skipped or out of retries")
    p.set_defaults(func=cmd_process)

    p = sub.add_parser("status", parents=[common], help="show recent meetings and their state")
    p.add_argument("--limit", type=int, default=20)
    p.set_defaults(func=cmd_status)

    p = sub.add_parser("doctor", parents=[common], help="check configuration and connections")
    p.add_argument("--record", action="store_true",
                   help="only check `meetnotes record` on this computer: the recording "
                        "endpoint and the audio devices")
    p.set_defaults(func=cmd_doctor)

    p = sub.add_parser("record", parents=[common],
                       help="record this computer's microphone and system audio (no bot)")
    p.add_argument("--title", help="the meeting's title (default: Claude suggests one)")
    p.add_argument("--language", help="spoken language code, e.g. es or en (default: detect)")
    p.add_argument("--server", help="recording endpoint URL (default MEETNOTES_INGEST_URL, "
                                    "http://127.0.0.1:18090)")
    p.add_argument("--flush", action="store_true",
                   help="only send audio left on disk by earlier recordings")
    p.set_defaults(func=cmd_record)

    p = sub.add_parser("stop", parents=[common], help="stop a running `meetnotes record`")
    p.set_defaults(func=cmd_stop)
    return parser


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    if not getattr(args, "func", None):
        parser.print_help()
        return 1
    return args.func(args)
