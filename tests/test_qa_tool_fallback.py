"""
Tests for the QA tool-use fallback provider selection.

Covers ``qa.reviewer._create_model_agentic_fallback`` — the Strata-only
fix: when no Claude/Codex/Gemini CLI exists, the QA file update is
delegated to the agentic variant of the same OpenAI-compatible (or
Ollama) provider that produced the text-only analysis.
"""

from pathlib import Path

import pytest


@pytest.fixture(autouse=True)
def _no_saved_endpoints(monkeypatch):
    """Force the env-var fallback path regardless of local settings DB."""
    import phase_config

    monkeypatch.setattr(phase_config, "_load_openai_endpoint_by_label", lambda label: None)
    monkeypatch.setattr(phase_config, "_load_first_openai_endpoint", lambda: None)
    monkeypatch.setenv("OPENAI_COMPATIBLE_BASE_URL", "http://strata.test:1234")
    monkeypatch.delenv("OPENAI_COMPATIBLE_API_KEY", raising=False)
    monkeypatch.delenv("OPENAI_API_KEY", raising=False)


class TestCreateModelAgenticFallback:
    def test_none_model_returns_none(self) -> None:
        from qa.reviewer import _create_model_agentic_fallback

        assert _create_model_agentic_fallback(None, Path(".")) is None

    def test_empty_model_returns_none(self) -> None:
        from qa.reviewer import _create_model_agentic_fallback

        assert _create_model_agentic_fallback("", Path(".")) is None

    def test_claude_model_returns_none(self) -> None:
        # Claude is handled by the CLI fallback chain, not here.
        from qa.reviewer import _create_model_agentic_fallback

        assert _create_model_agentic_fallback("claude-sonnet-4-5", Path(".")) is None

    def test_openai_compatible_builds_agentic_provider(self, tmp_path) -> None:
        from providers.openai_compatible_agentic import (
            OpenAICompatibleAgenticProvider,
        )
        from qa.reviewer import _create_model_agentic_fallback

        provider = _create_model_agentic_fallback(
            "openai-compatible:qwen4-test", tmp_path
        )
        assert isinstance(provider, OpenAICompatibleAgenticProvider)
        assert provider._base_url == "http://strata.test:1234"
        assert provider._model == "qwen4-test"

    def test_ollama_builds_agentic_provider(self, tmp_path) -> None:
        from providers.ollama_agentic import OllamaAgenticProvider
        from qa.reviewer import _create_model_agentic_fallback

        provider = _create_model_agentic_fallback("ollama:llama3.2", tmp_path)
        assert isinstance(provider, OllamaAgenticProvider)
        assert provider._model == "llama3.2"


class TestRunQaAgentSessionSignature:
    """The model kwarg must be accepted (backward-compatible default)."""

    def test_model_kwarg_exists(self) -> None:
        import inspect

        from qa.reviewer import run_qa_agent_session

        params = inspect.signature(run_qa_agent_session).parameters
        assert "model" in params
        assert params["model"].default is None

    @pytest.mark.parametrize(
        "model,expected",
        [
            (None, None),
            ("claude-sonnet-4-5", None),
            ("openai-compatible:qwen4-test", "OpenAICompatibleAgenticProvider"),
            ("ollama:llama3.2", "OllamaAgenticProvider"),
        ],
    )
    def test_fallback_selection(self, model, expected, tmp_path) -> None:
        from qa.reviewer import _create_model_agentic_fallback

        result = _create_model_agentic_fallback(model, tmp_path)
        if expected is None:
            assert result is None
        else:
            assert result is not None
            assert type(result).__name__ == expected
