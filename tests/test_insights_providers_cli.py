"""Tests for insights CLI providers: cross-platform resolution + graceful skip.

The Claude/Codex/Gemini providers must not require `bash -l -c` (POSIX-only)
to run their CLIs, and must skip gracefully (return "", broadcast an error
event) when the CLI binary is not installed — this is a background feature.
"""

import asyncio
import sys
from pathlib import Path

import pytest

# Add web-server to path so we can import server modules
sys.path.insert(0, str(Path(__file__).parent.parent / "apps" / "web-server"))

from server.services.insights_providers import claude_provider as claude_mod
from server.services.insights_providers import codex_provider as codex_mod
from server.services.insights_providers import gemini_provider as gemini_mod
from server.services.insights_providers.claude_provider import ClaudeProvider


def _install_broadcast_recorder(monkeypatch, mod, collected: list):
    async def _record(event_name, payload):
        collected.append((event_name, payload))

    monkeypatch.setattr(mod, "broadcast_event", _record)


def _send(provider, message="hi"):
    return asyncio.run(
        provider.send_message(Path("."), "proj-1", message, None, None, None)
    )


# ---------------------------------------------------------------------------
# Resolution helper usage
# ---------------------------------------------------------------------------


def test_claude_resolve_uses_shared_helper_and_caches(monkeypatch):
    calls: list[str] = []

    def _fake_resolve(name):
        calls.append(name)
        return r"C:\npm\claude.cmd"

    monkeypatch.setattr(claude_mod, "resolve_cli_binary", _fake_resolve)

    provider = ClaudeProvider()
    assert provider._resolve_claude_path() == r"C:\npm\claude.cmd"
    # second call is served from cache — helper invoked exactly once
    assert provider._resolve_claude_path() == r"C:\npm\claude.cmd"
    assert calls == ["claude"]


def test_claude_resolve_returns_none_when_missing(monkeypatch):
    monkeypatch.setattr(claude_mod, "resolve_cli_binary", lambda name: None)
    assert ClaudeProvider()._resolve_claude_path() is None


def test_claude_detect_not_available_when_cli_missing(monkeypatch):
    monkeypatch.setattr(claude_mod, "resolve_cli_binary", lambda name: None)
    monkeypatch.setattr(
        ClaudeProvider, "_resolve_claude_token", lambda self: (None, None, None)
    )

    info = asyncio.run(ClaudeProvider().detect())
    assert info.provider == "claude"
    assert info.available is False


# ---------------------------------------------------------------------------
# Graceful skip when the CLI is not installed (no subprocess spawned)
# ---------------------------------------------------------------------------


def test_claude_send_message_skips_gracefully(monkeypatch):
    collected: list = []
    monkeypatch.setattr(claude_mod, "resolve_cli_binary", lambda name: None)
    _install_broadcast_recorder(monkeypatch, claude_mod, collected)

    assert _send(ClaudeProvider()) == ""
    assert collected, "expected an insights:chunk event"
    event_name, payload = collected[0]
    assert event_name == "insights:chunk"
    assert payload["type"] == "error"
    assert payload["projectId"] == "proj-1"


def test_codex_send_message_skips_gracefully(monkeypatch):
    from server.services.insights_providers.codex_provider import CodexProvider

    collected: list = []
    monkeypatch.setattr(codex_mod, "resolve_cli_binary", lambda name: None)
    _install_broadcast_recorder(monkeypatch, codex_mod, collected)

    assert _send(CodexProvider()) == ""
    assert collected and collected[0][1]["type"] == "error"


def test_gemini_send_message_skips_gracefully(monkeypatch):
    from server.services.insights_providers.gemini_provider import GeminiProvider

    collected: list = []
    monkeypatch.setattr(gemini_mod, "resolve_cli_binary", lambda name: None)
    _install_broadcast_recorder(monkeypatch, gemini_mod, collected)

    assert _send(GeminiProvider()) == ""
    assert collected and collected[0][1]["type"] == "error"


def test_gemini_detect_not_installed_when_cli_missing(monkeypatch):
    from server.services.insights_providers.gemini_provider import GeminiProvider

    monkeypatch.setattr(gemini_mod, "resolve_cli_binary", lambda name: None)

    info = asyncio.run(GeminiProvider().detect())
    assert info.provider == "gemini"
    assert info.available is False
    assert info.models == []


@pytest.mark.parametrize("module_name", ["claude", "codex", "gemini"])
def test_no_login_shell_invocation_in_provider_sources(module_name):
    """Regression guard: providers must not shell out via bash -l -c anymore."""
    import importlib

    mod = importlib.import_module(
        f"server.services.insights_providers.{module_name}_provider"
    )
    source = Path(mod.__file__).read_text(encoding="utf-8")
    assert '"bash"' not in source, (
        f"{module_name}_provider.py still invokes bash directly"
    )
