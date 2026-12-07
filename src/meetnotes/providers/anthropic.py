"""Claude through the Anthropic Messages API (API key), with structured JSON output."""

from __future__ import annotations

import copy

from meetnotes.http import error_detail, new_session
from meetnotes.notes import LLMNotes
from meetnotes.providers.base import (
    ProviderError,
    build_merge_prompt,
    build_user_prompt,
    parse_notes,
)
from meetnotes.transcript import MeetingMeta

ANTHROPIC_URL = "https://api.anthropic.com/v1/messages"
ANTHROPIC_VERSION = "2023-06-01"
MAX_TOKENS = 16000
REQUEST_TIMEOUT = 600  # long transcripts can take a few minutes
DEFAULT_MAX_CHARS = 600_000  # ~150k tokens at ~4 chars/token


def strict_schema(schema: dict) -> dict:
    """Make a pydantic JSON schema acceptable for structured outputs.

    Every object gets `additionalProperties: false`; `default` and `title` keys are dropped.
    """
    schema = copy.deepcopy(schema)

    def walk(node):
        if isinstance(node, dict):
            node.pop("default", None)
            node.pop("title", None)
            if node.get("type") == "object":
                node["additionalProperties"] = False
            for key, value in list(node.items()):
                if key == "properties" and isinstance(value, dict):
                    for prop in value.values():
                        walk(prop)
                else:
                    walk(value)
        elif isinstance(node, list):
            for item in node:
                walk(item)

    walk(schema)
    return schema


NOTES_SCHEMA = strict_schema(LLMNotes.model_json_schema())


def split_lines(text: str, max_chars: int) -> list[str]:
    """Split text into chunks of at most max_chars, on line boundaries where possible."""
    chunks: list[str] = []
    current: list[str] = []
    size = 0
    for line in text.splitlines():
        while len(line) > max_chars:  # a single huge line: hard split
            if current:
                chunks.append("\n".join(current))
                current, size = [], 0
            chunks.append(line[:max_chars])
            line = line[max_chars:]
        if size + len(line) + 1 > max_chars and current:
            chunks.append("\n".join(current))
            current, size = [], 0
        current.append(line)
        size += len(line) + 1
    if current:
        chunks.append("\n".join(current))
    return chunks


class AnthropicProvider:
    name = "anthropic"

    def __init__(self, api_key: str, model: str, notes_language: str, system_prompt: str,
                 session=None, max_chars: int = DEFAULT_MAX_CHARS):
        self._api_key = api_key
        self.model = model
        self.notes_language = notes_language
        self.system_prompt = system_prompt
        self.session = session or new_session()
        self.max_chars = max_chars

    def generate(self, transcript: str, meta: MeetingMeta) -> LLMNotes:
        if len(transcript) <= self.max_chars:
            return self._call(build_user_prompt(transcript, meta, self.notes_language))
        chunks = split_lines(transcript, self.max_chars)
        partials = [
            self._call(build_user_prompt(chunk, meta, self.notes_language, (i, len(chunks))))
            for i, chunk in enumerate(chunks, 1)
        ]
        return self._call(build_merge_prompt(partials, meta, self.notes_language))

    def _call(self, user_prompt: str) -> LLMNotes:
        body = {
            "model": self.model,
            "max_tokens": MAX_TOKENS,
            "system": self.system_prompt,
            "messages": [{"role": "user", "content": user_prompt}],
            "output_config": {"format": {"type": "json_schema", "schema": NOTES_SCHEMA}},
        }
        headers = {
            "x-api-key": self._api_key,
            "anthropic-version": ANTHROPIC_VERSION,
            "content-type": "application/json",
        }
        try:
            resp = self.session.post(ANTHROPIC_URL, headers=headers, json=body,
                                     timeout=REQUEST_TIMEOUT)
        except Exception as exc:
            raise ProviderError(f"Cannot reach the Anthropic API: {exc}") from exc
        if not 200 <= resp.status_code < 300:
            raise ProviderError(
                f"Anthropic API error ({resp.status_code}): {error_detail(resp)}"
            )
        try:
            data = resp.json()
        except ValueError as exc:
            raise ProviderError("Anthropic API returned a non-JSON response.") from exc
        stop = data.get("stop_reason")
        if stop in ("refusal", "max_tokens"):
            raise ProviderError(f"The model stopped early (stop_reason: {stop}).")
        text = "".join(
            block.get("text", "") for block in data.get("content") or []
            if isinstance(block, dict) and block.get("type") == "text"
        )
        return parse_notes(text)
