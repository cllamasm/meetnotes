"""Language model providers that turn a transcript into notes."""

from __future__ import annotations

from meetnotes.config import Settings
from meetnotes.providers.base import NotesProvider, ProviderError, load_system_prompt

__all__ = ["NotesProvider", "ProviderError", "get_provider"]


def get_provider(settings: Settings, session=None) -> NotesProvider:
    system_prompt = load_system_prompt(settings.prompt_file)
    if settings.provider == "anthropic":
        from meetnotes.providers.anthropic import AnthropicProvider

        if not settings.anthropic_api_key:
            raise ProviderError("ANTHROPIC_API_KEY is not set.")
        return AnthropicProvider(settings.anthropic_api_key, settings.model,
                                 settings.notes_language, system_prompt, session=session)
    if settings.provider == "claude-cli":
        from meetnotes.providers.claude_cli import ClaudeCliProvider

        return ClaudeCliProvider(settings.model, settings.notes_language, system_prompt)
    raise ProviderError(f"Unknown provider '{settings.provider}'.")
