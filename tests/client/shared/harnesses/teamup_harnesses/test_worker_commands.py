"""Native worker turn boundaries."""

import json
import os
from pathlib import Path

import pytest
from teamup_harnesses.workers import _command, _decode, _environment


def stream(*events):
    return b"\n".join(json.dumps(event).encode() for event in events)


@pytest.mark.parametrize("kind,events", [
    ("dsh", [{"type": "session", "sessionId": "original"}, {"type": "final", "text": "answer"}]),
    ("codex", [
        {"type": "thread.started", "thread_id": "original"},
        {"type": "item.completed", "item": {"type": "agent_message", "text": "answer"}},
        {"type": "turn.completed"},
    ]),
    ("claude-code", [{"type": "result", "subtype": "success", "is_error": False,
                      "session_id": "original", "result": "answer"}]),
])
def test_refuse_incomplete_switched_or_ambiguous_turns(kind, events):
    assert _decode(kind, stream(*events), "original") == ("original", "answer")
    with pytest.raises(ValueError):
        _decode(kind, stream(*events), "other")
    for invalid in (events[:-1], events * 2, events + [{"type": "error"}]):
        with pytest.raises(ValueError):
            _decode(kind, stream(*invalid), None)
    with pytest.raises(ValueError):
        _command(kind, Path("unused"), "--resume")


@pytest.mark.parametrize("kind,permitted", [
    ("codex", "CODEX_API_KEY"), ("claude-code", "ANTHROPIC_API_KEY"), ("dsh", "DEEPSEEK_API_KEY"),
])
def test_native_environment_is_scoped(tmp_path, monkeypatch, kind, permitted):
    keys = {"CODEX_API_KEY", "ANTHROPIC_API_KEY", "DEEPSEEK_API_KEY", "TEAMUP_SOCKET",
            "TEAMUP_BINDING_KEY", "CLAUDE_CODE_SESSION_ID", "CODEX_THREAD_ID", "DSH_SESSION_ID"}
    for key in keys:
        monkeypatch.setenv(key, "unrelated")
    env = _environment(kind, tmp_path / "tool", tmp_path)
    assert env["HOME"] == os.fspath(tmp_path)
    assert keys.intersection(env) == {permitted}
