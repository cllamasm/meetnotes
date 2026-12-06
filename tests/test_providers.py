import json
import subprocess
from datetime import UTC, datetime

import pytest
from fakes import FakeResponse, FakeSession

from meetnotes.config import Settings
from meetnotes.notes import LLMNotes
from meetnotes.providers import get_provider
from meetnotes.providers.anthropic import ANTHROPIC_URL, AnthropicProvider
from meetnotes.providers.base import ProviderError, build_user_prompt, load_system_prompt
from meetnotes.providers.claude_cli import ClaudeCliProvider, check_login
from meetnotes.transcript import MeetingMeta

META = MeetingMeta(meeting_id=1, platform="google_meet", native_id="abc", title="Weekly review",
                   date=datetime(2026, 12, 2, 9, 0, tzinfo=UTC), duration_minutes=30,
                   language="es", attendees=["Ana", "Luis"])

NOTES = {"summary": "We agreed to replace the sensor.", "key_points": ["Three stops"],
         "decisions": ["Replace sensor on Friday"],
         "action_items": [{"task": "Order the spare part", "owner": "Luis", "due": None}],
         "open_questions": [], "title_suggestion": "Line 2 review"}


def message(payload, stop_reason="end_turn"):
    text = payload if isinstance(payload, str) else json.dumps(payload)
    return {"type": "message", "stop_reason": stop_reason,
            "content": [{"type": "thinking", "thinking": ""}, {"type": "text", "text": text}]}


def provider(session, **kw):
    return AnthropicProvider("sk-test", "claude-sonnet-5-5", "auto", "SYSTEM", session=session,
                             **kw)


def test_anthropic_request_shape():
    s = FakeSession().route("POST", ANTHROPIC_URL, json=message(NOTES))
    provider(s).generate("[00:00:01] Ana: hello", META)
    call = s.calls[0]
    assert call.url == ANTHROPIC_URL
    assert call.headers["x-api-key"] == "sk-test"
    assert call.headers["anthropic-version"] == "2023-06-01"
    body = call.json
    assert body["model"] == "claude-sonnet-5-5"
    assert body["system"] == "SYSTEM"
    assert "tool_choice" not in body
    fmt = body["output_config"]["format"]
    assert fmt["type"] == "json_schema"
    schema = fmt["schema"]
    assert set(schema["properties"]) >= {"summary", "decisions", "action_items"}
    assert schema["additionalProperties"] is False
    item = schema["$defs"]["ActionItem"]
    assert item["additionalProperties"] is False
    assert "[00:00:01] Ana: hello" in body["messages"][0]["content"]


def test_anthropic_parses_structured_output():
    s = FakeSession().route("POST", ANTHROPIC_URL, json=message(NOTES))
    notes = provider(s).generate("t", META)
    assert isinstance(notes, LLMNotes)
    assert notes.action_items[0].owner == "Luis"
    assert notes.title_suggestion == "Line 2 review"


def test_anthropic_invalid_tool_input_raises_provider_error():
    for bad in ('{"key_points": ["x"]}', "Sure! Here are the notes", json.dumps(NOTES)[:40]):
        s = FakeSession().route("POST", ANTHROPIC_URL, json=message(bad))
        with pytest.raises(ProviderError):
            provider(s).generate("t", META)


def test_anthropic_refusal_or_truncation_raises_provider_error():
    for reason in ("refusal", "max_tokens"):
        s = FakeSession().route("POST", ANTHROPIC_URL, json=message(NOTES, stop_reason=reason))
        with pytest.raises(ProviderError, match=reason):
            provider(s).generate("t", META)


def test_anthropic_http_error_raises_provider_error():
    s = FakeSession().route("POST", ANTHROPIC_URL, status=401,
                            json={"type": "error", "error": {"message": "invalid x-api-key"}})
    with pytest.raises(ProviderError) as exc:
        provider(s).generate("t", META)
    assert "401" in str(exc.value) and "invalid x-api-key" in str(exc.value)
    assert "sk-test" not in str(exc.value)


def test_chunking_makes_n_plus_one_calls():
    s = FakeSession().route("POST", ANTHROPIC_URL, json=message(NOTES))
    transcript = "\n".join(f"[00:00:{i:02d}] Ana: " + "word " * 10 for i in range(30))
    notes = provider(s, max_chars=500).generate(transcript, META)
    assert notes.summary
    n_chunks = len(s.calls) - 1
    assert n_chunks >= 2
    for call in s.calls[:-1]:
        assert len(call.json["messages"][0]["content"]) < 500 + 2000  # chunk + prompt header
    merge_prompt = s.calls[-1].json["messages"][0]["content"]
    assert "Order the spare part" in merge_prompt  # partial notes JSON is included
    assert "[00:00:00]" not in merge_prompt


def test_single_call_when_under_budget():
    s = FakeSession().route("POST", ANTHROPIC_URL, json=message(NOTES))
    provider(s).generate("short", META)
    assert len(s.calls) == 1


def fake_runner(stdout="", returncode=0, exc=None):
    calls = []

    def run(cmd, **kw):
        calls.append((cmd, kw))
        if exc:
            raise exc
        return subprocess.CompletedProcess(cmd, returncode, stdout=stdout, stderr="boom")

    run.calls = calls
    return run


def test_claude_cli_extracts_json_with_surrounding_text():
    result = "Here are the notes:\n```json\n" + json.dumps(NOTES) + "\n```\nDone {not json}"
    runner = fake_runner(json.dumps({"type": "result", "result": result}))
    notes = ClaudeCliProvider("claude-sonnet-5-5", "auto", "SYSTEM", runner=runner).generate(
        "transcript text", META)
    assert notes.decisions == ["Replace sensor on Friday"]
    cmd, kw = runner.calls[0]
    assert cmd[:4] == ["claude", "-p", "--output-format", "json"]
    assert "--model" in cmd and "claude-sonnet-5-5" in cmd
    assert "transcript text" in kw["input"]


def test_claude_cli_missing_binary_raises():
    runner = fake_runner(exc=FileNotFoundError("claude"))
    with pytest.raises(ProviderError, match="claude"):
        ClaudeCliProvider("m", "auto", "S", runner=runner).generate("t", META)


def test_claude_cli_failures_raise_provider_error():
    cases = [fake_runner("", returncode=1), fake_runner("not json"),
             fake_runner(json.dumps({"result": "no json here"})),
             fake_runner(json.dumps({"result": '{"summary": 5}'}))]
    for runner in cases:
        with pytest.raises(ProviderError):
            ClaudeCliProvider("m", "auto", "S", runner=runner).generate("t", META)


def test_user_prompt_includes_language_instruction():
    auto = build_user_prompt("T", META, "auto")
    assert "language of the meeting" in auto and "es" in auto
    forced = build_user_prompt("T", META, "en")
    assert "Write the notes in en" in forced
    assert "Weekly review" in auto and "Ana, Luis" in auto


def test_system_prompt_default_and_override(tmp_path):
    default = load_system_prompt(None)
    assert "never invent" in default.lower()
    f = tmp_path / "p.md"
    f.write_text("custom")
    assert load_system_prompt(f) == "custom"


def test_get_provider_from_settings():
    s = Settings(vexa_api_key="k", anthropic_api_key="a")
    assert isinstance(get_provider(s, session=FakeSession()), AnthropicProvider)
    s2 = Settings(vexa_api_key="k", provider="claude-cli")
    assert isinstance(get_provider(s2), ClaudeCliProvider)
    with pytest.raises(ProviderError):
        get_provider(Settings(provider="nope"))


def test_anthropic_non_json_error_body():
    s = FakeSession().route("POST", ANTHROPIC_URL,
                            responses=[FakeResponse(529, text="Overloaded")])
    with pytest.raises(ProviderError, match="529"):
        provider(s).generate("t", META)


def test_check_login_ok():
    calls = []

    def run(cmd, **kw):
        calls.append(cmd)
        return subprocess.CompletedProcess(cmd, 0, stdout='{"result": "OK", "is_error": false}',
                                           stderr="")

    check_login(runner=run)
    assert calls[0][:2] == ["claude", "-p"]


def test_check_login_not_logged_in():
    def run(cmd, **kw):
        return subprocess.CompletedProcess(cmd, 1, stdout="",
                                           stderr="Invalid API key · Please run /login")

    with pytest.raises(ProviderError, match="log in"):
        check_login(runner=run)


def test_check_login_error_result():
    def run(cmd, **kw):
        return subprocess.CompletedProcess(
            cmd, 0, stdout='{"result": "Not logged in", "is_error": true}', stderr="")

    with pytest.raises(ProviderError, match="log in"):
        check_login(runner=run)
