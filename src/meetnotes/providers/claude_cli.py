"""Claude through the local Claude Code CLI (`claude -p`). For personal, non-Docker use."""

from __future__ import annotations

import json
import subprocess

from meetnotes.notes import LLMNotes
from meetnotes.providers.base import ProviderError, build_user_prompt, parse_notes
from meetnotes.transcript import MeetingMeta

CLI_TIMEOUT = 900

JSON_INSTRUCTIONS = (
    "\n\nAnswer with a single JSON object and nothing else, with these keys: "
    '"summary" (string), "key_points" (list of strings), "decisions" (list of strings), '
    '"action_items" (list of {"task": string, "owner": string or null, "due": string or '
    'null}), "open_questions" (list of strings), "title_suggestion" (string or null).'
)


class ClaudeCliProvider:
    name = "claude-cli"

    def __init__(self, model: str, notes_language: str, system_prompt: str,
                 runner=subprocess.run):
        self.model = model
        self.notes_language = notes_language
        self.system_prompt = system_prompt
        self.runner = runner

    def generate(self, transcript: str, meta: MeetingMeta) -> LLMNotes:
        prompt = (
            f"{self.system_prompt}\n\n"
            f"{build_user_prompt(transcript, meta, self.notes_language)}{JSON_INSTRUCTIONS}"
        )
        cmd = ["claude", "-p", "--output-format", "json", "--model", self.model]
        try:
            proc = self.runner(cmd, input=prompt, capture_output=True, text=True,
                               timeout=CLI_TIMEOUT)
        except FileNotFoundError as exc:
            raise ProviderError(
                "The `claude` command was not found. Install Claude Code and log in, "
                "or use MEETNOTES_PROVIDER=anthropic."
            ) from exc
        except subprocess.TimeoutExpired as exc:
            raise ProviderError("`claude -p` timed out.") from exc
        if proc.returncode != 0:
            detail = (proc.stderr or proc.stdout or "").strip()[:300]
            raise ProviderError(f"`claude -p` failed (exit {proc.returncode}): {detail}")
        try:
            envelope = json.loads(proc.stdout)
        except ValueError as exc:
            raise ProviderError("`claude -p` did not return JSON output.") from exc
        result = envelope.get("result") if isinstance(envelope, dict) else None
        if not isinstance(result, str) or envelope.get("is_error"):
            raise ProviderError(f"`claude -p` returned no result: {str(envelope)[:300]}")
        return parse_notes(result)


LOGIN_FIX = ("log in to Claude Code first: run `claude` and type /login (in the all-local "
             "Docker stack: `docker compose run --rm -it --entrypoint claude meetnotes`)")


def check_login(runner=subprocess.run) -> None:
    """Raise ProviderError unless `claude -p` answers, i.e. Claude Code is logged in."""
    cmd = ["claude", "-p", "Reply with OK", "--output-format", "json"]
    try:
        proc = runner(cmd, capture_output=True, text=True, timeout=120)
    except FileNotFoundError as exc:
        raise ProviderError("The `claude` command was not found.") from exc
    except subprocess.TimeoutExpired as exc:
        raise ProviderError(f"`claude -p` did not answer in time; {LOGIN_FIX}.") from exc
    detail = (proc.stderr or proc.stdout or "").strip()[:200]
    if proc.returncode != 0:
        raise ProviderError(f"Claude Code cannot answer ({detail}); {LOGIN_FIX}.")
    try:
        envelope = json.loads(proc.stdout)
    except ValueError:
        envelope = None
    if not isinstance(envelope, dict) or envelope.get("is_error"):
        raise ProviderError(f"Claude Code cannot answer ({detail}); {LOGIN_FIX}.")
