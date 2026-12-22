#!/usr/bin/env python3
"""
Tests for ToolRepeatGuard and its wiring into the agentic providers
===================================================================

Covers:
- ToolRepeatGuard unit behaviour (counting, corrective, halt, reset)
- Threshold resolution (default, env var, explicit arg)
- OpenAICompatibleAgenticProvider: repeated identical failing tool call
  triggers a corrective warning, then halts the session (bounded turns)
- OllamaAgenticProvider: same behaviour
- A successful call resets the counter (no false positives on alternating
  failures)

HTTP is mocked (urlopen patch / _http_post patch) — no network needed.
"""

from __future__ import annotations

import asyncio
import json
import sys
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest

# ---------------------------------------------------------------------------
# SDK pre-mock — providers.factory imports claude path lazily but be safe
# ---------------------------------------------------------------------------

if "claude_agent_sdk" not in sys.modules:
    _sdk_mock = MagicMock()
    _sdk_mock.ClaudeSDKClient = MagicMock()
    _sdk_mock.ClaudeAgentOptions = MagicMock()
    _sdk_mock.HookMatcher = MagicMock()
    sys.modules["claude_agent_sdk"] = _sdk_mock
    sys.modules["claude_agent_sdk.types"] = MagicMock()

_BACKEND = Path(__file__).parent.parent / "apps" / "backend"
if str(_BACKEND) not in sys.path:
    sys.path.insert(0, str(_BACKEND))

from providers.ollama_agentic import OllamaAgenticProvider  # noqa: E402
from providers.openai_compatible_agentic import (  # noqa: E402
    OpenAICompatibleAgenticProvider,
)
from providers.tool_repeat_guard import (  # noqa: E402
    CORRECTIVE_SUFFIX_TEMPLATE,
    ToolRepeatGuard,
    resolve_repeat_guard_threshold,
)

# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _run(coro):
    return asyncio.run(coro)


async def _collect_openai(provider) -> list:
    return [msg async for msg in provider.receive_response()]


async def _collect_ollama(provider) -> list:
    return [msg async for msg in provider.receive_response()]


def _mock_urlopen_response(payload: dict) -> MagicMock:
    raw = json.dumps(payload).encode("utf-8")
    cm = MagicMock()
    cm.__enter__ = MagicMock(
        return_value=MagicMock(
            read=MagicMock(return_value=raw),
            getcode=MagicMock(return_value=200),
        )
    )
    cm.__exit__ = MagicMock(return_value=False)
    return cm


def _openai_tool_response(name: str, args: dict, call_id: str = "call_x") -> dict:
    return {
        "choices": [
            {
                "message": {
                    "role": "assistant",
                    "content": "",
                    "tool_calls": [
                        {
                            "id": call_id,
                            "type": "function",
                            "function": {
                                "name": name,
                                "arguments": json.dumps(args),
                            },
                        }
                    ],
                },
                "finish_reason": "tool_calls",
            }
        ]
    }


def _openai_text_response(text: str) -> dict:
    return {
        "choices": [
            {
                "message": {"role": "assistant", "content": text},
                "finish_reason": "stop",
            }
        ]
    }


def _ollama_tool_response(name: str, args: dict) -> dict:
    return {
        "message": {
            "role": "assistant",
            "content": "",
            "tool_calls": [
                {"function": {"name": name, "arguments": args}}
            ],
        }
    }


def _ollama_text_response(text: str) -> dict:
    return {
        "message": {"role": "assistant", "content": text, "tool_calls": None}
    }


def _result_blocks(message) -> list:
    return [
        b
        for b in message.content
        if type(b).__name__ == "ToolResultBlock"
    ]


def _text_of(message) -> str:
    return " ".join(
        b.text for b in message.content if type(b).__name__ == "TextBlock"
    )


# ===========================================================================
# Unit tests: ToolRepeatGuard
# ===========================================================================


class TestToolRepeatGuardUnit:
    def test_key_stable_across_dict_order(self):
        k1 = ToolRepeatGuard.key_for("Bash", {"command": "ls", "cwd": "/"})
        k2 = ToolRepeatGuard.key_for("Bash", {"cwd": "/", "command": "ls"})
        assert k1 == k2

    def test_key_differs_on_args(self):
        k1 = ToolRepeatGuard.key_for("Bash", {"command": "notes"})
        k2 = ToolRepeatGuard.key_for("Bash", {"command": "ls"})
        assert k1 != k2

    def test_failure_counting_and_corrective_point(self):
        g = ToolRepeatGuard(threshold=3)
        key = ToolRepeatGuard.key_for("Bash", {"command": "notes"})
        assert g.note_failure(key) is False  # 1
        assert g.note_failure(key) is False  # 2
        assert g.note_failure(key) is True   # 3 == threshold → corrective

    def test_should_halt_only_at_or_above_threshold(self):
        g = ToolRepeatGuard(threshold=3)
        key = ToolRepeatGuard.key_for("Bash", {"command": "notes"})
        assert g.should_halt(key) is False
        g.note_failure(key)
        g.note_failure(key)
        assert g.should_halt(key) is False
        g.note_failure(key)
        assert g.should_halt(key) is True

    def test_success_resets_counter(self):
        g = ToolRepeatGuard(threshold=3)
        key = ToolRepeatGuard.key_for("Bash", {"command": "notes"})
        g.note_failure(key)
        g.note_failure(key)
        g.note_success(key)
        assert g.should_halt(key) is False
        assert g.note_failure(key) is False  # back to 1

    def test_threshold_one_fires_immediately(self):
        g = ToolRepeatGuard(threshold=1)
        key = ToolRepeatGuard.key_for("Read", {"file_path": "/nope"})
        assert g.note_failure(key) is True
        assert g.should_halt(key) is True

    def test_keys_are_independent(self):
        g = ToolRepeatGuard(threshold=2)
        k1 = ToolRepeatGuard.key_for("Read", {"file_path": "/a"})
        k2 = ToolRepeatGuard.key_for("Read", {"file_path": "/b"})
        g.note_failure(k1)
        g.note_failure(k1)
        assert g.should_halt(k1) is True
        assert g.should_halt(k2) is False


class TestThresholdResolution:
    def test_default_is_five(self, monkeypatch):
        monkeypatch.delenv("AGENTIC_REPEAT_GUARD_THRESHOLD", raising=False)
        assert resolve_repeat_guard_threshold() == 5

    def test_env_override(self, monkeypatch):
        monkeypatch.setenv("AGENTIC_REPEAT_GUARD_THRESHOLD", "7")
        assert resolve_repeat_guard_threshold() == 7

    @pytest.mark.parametrize("raw", ["abc", "0", "-3", ""])
    def test_invalid_env_falls_back_to_default(self, monkeypatch, raw):
        monkeypatch.setenv("AGENTIC_REPEAT_GUARD_THRESHOLD", raw)
        assert resolve_repeat_guard_threshold() == 5

    def test_provider_respects_env(self, monkeypatch, tmp_path):
        monkeypatch.setenv("AGENTIC_REPEAT_GUARD_THRESHOLD", "3")
        p = OpenAICompatibleAgenticProvider(working_dir=tmp_path)
        assert p._repeat_guard.threshold == 3

    def test_provider_explicit_arg_wins(self, tmp_path):
        p = OpenAICompatibleAgenticProvider(
            working_dir=tmp_path, repeat_guard_threshold=9
        )
        assert p._repeat_guard.threshold == 9

    def test_ollama_provider_respects_env(self, monkeypatch, tmp_path):
        monkeypatch.setenv("AGENTIC_REPEAT_GUARD_THRESHOLD", "4")
        p = OllamaAgenticProvider(working_dir=tmp_path)
        assert p._repeat_guard.threshold == 4


# ===========================================================================
# OpenAI-compatible agentic loop: repeated failing call is bounded
# ===========================================================================


class TestOpenAIRepeatGuardLoop:
    def test_identical_failing_call_halts_after_corrective(
        self, tmp_path: Path
    ) -> None:
        """The model re-issues the same failing Read forever.

        With threshold=3 the expected flow is:
          turn 1: fail (count 1)
          turn 2: fail (count 2)
          turn 3: fail (count 3 → corrective appended to result)
          turn 4: guard halts BEFORE executing → session ends
        So at most 4 HTTP calls instead of max_turns (200).
        """
        provider = OpenAICompatibleAgenticProvider(
            working_dir=tmp_path,
            tool_names=["Read"],
            repeat_guard_threshold=3,
        )

        missing = tmp_path / "does_not_exist.txt"
        broken_call = _openai_tool_response("Read", {"file_path": str(missing)})

        http_calls = {"n": 0}

        def fake_urlopen(*args, **kwargs):
            http_calls["n"] += 1
            assert http_calls["n"] <= 10, "guard failed to bound the loop"
            return _mock_urlopen_response(broken_call)

        with patch(
            "providers.openai_compatible_agentic.urllib.request.urlopen",
            side_effect=fake_urlopen,
        ):
            _run(provider.query("read it"))
            messages = _run(_collect_openai(provider))

        # 3 executed turns × (Assistant + User) + turn-4 Assistant (tool
        # blocks yielded before execution) + stop notice
        assert http_calls["n"] == 4
        assert [type(m).__name__ for m in messages] == [
            "AssistantMessage",
            "UserMessage",
            "AssistantMessage",
            "UserMessage",
            "AssistantMessage",
            "UserMessage",
            "AssistantMessage",
            "AssistantMessage",  # stop notice
        ]

        # Corrective warning appended on the 3rd failure (index 5)
        third_results = _result_blocks(messages[5])
        assert len(third_results) == 1
        assert "REPEAT GUARD" in str(third_results[0].content)
        assert CORRECTIVE_SUFFIX_TEMPLATE.format(threshold=3).strip() in str(
            third_results[0].content
        )
        assert third_results[0].is_error is True

        # Last message is the halt notice
        assert "Stopped" in _text_of(messages[-1])

    def test_isolated_keys_no_false_halt(self, tmp_path: Path) -> None:
        """One failing call interleaved with successes on other keys.

        Counters are per (tool, args) key: successes on Read(existing)
        must not mask or reset the failing key, and the guard must not
        fire spuriously.  Pattern with threshold=3:
          t1 Read(missing)  → fail (count 1)
          t2 Read(existing) → success (its own key)
          t3 Read(existing) → success
          t4 Read(missing)  → fail (count 2)
          t5 final text     → normal finish, no corrective, no halt
        """
        provider = OpenAICompatibleAgenticProvider(
            working_dir=tmp_path,
            tool_names=["Read"],
            repeat_guard_threshold=3,
        )

        missing = tmp_path / "does_not_exist.txt"
        existing = tmp_path / "exists.txt"
        existing.write_text("ok")

        responses = [
            _openai_tool_response("Read", {"file_path": str(missing)}, "c1"),
            _openai_tool_response("Read", {"file_path": str(existing)}, "c2"),
            _openai_tool_response("Read", {"file_path": str(existing)}, "c3"),
            _openai_tool_response("Read", {"file_path": str(missing)}, "c4"),
            _openai_text_response("Done, all read."),
        ]

        with patch(
            "providers.openai_compatible_agentic.urllib.request.urlopen",
            side_effect=[_mock_urlopen_response(r) for r in responses],
        ):
            _run(provider.query("read files"))
            messages = _run(_collect_openai(provider))

        # No corrective, no halt: 4 tool turns + final text turn
        assert all(
            "REPEAT GUARD" not in str(b.content)
            for m in messages
            if type(m).__name__ == "UserMessage"
            for b in _result_blocks(m)
        )
        assert _text_of(messages[-1]) == "Done, all read."


# ===========================================================================
# Ollama agentic loop: same bounded behaviour
# ===========================================================================


class TestOllamaRepeatGuardLoop:
    def test_identical_failing_call_halts_after_corrective(
        self, tmp_path: Path
    ) -> None:
        provider = OllamaAgenticProvider(
            working_dir=tmp_path,
            tool_names=["Read"],
            repeat_guard_threshold=3,
        )

        missing = tmp_path / "does_not_exist.txt"
        broken_call = _ollama_tool_response("Read", {"file_path": str(missing)})

        http_calls = {"n": 0}

        def fake_post(url, payload):
            http_calls["n"] += 1
            assert http_calls["n"] <= 10, "guard failed to bound the loop"
            return broken_call

        with patch.object(provider, "_http_post", side_effect=fake_post):
            _run(provider.query("read it"))
            messages = _run(_collect_ollama(provider))

        assert http_calls["n"] == 4
        # 3 tool turns × 2 + turn-4 Assistant + stop notice
        assert len(messages) == 8

        third_results = _result_blocks(messages[5])
        assert len(third_results) == 1
        assert "REPEAT GUARD" in str(third_results[0].content)
        assert "Stopped" in _text_of(messages[-1])


if __name__ == "__main__":
    pytest.main([__file__, "-v"])
