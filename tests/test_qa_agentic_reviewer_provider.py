"""
Tests for agentic QA reviewer routing.

Covers the agentic-QA-reviewer fix from the 23.12.2026 apimaker live
investigation (``qa.loop._create_qa_reviewer_provider``).

The QA prompt requires tool use (Read/Bash/Write) to review code and write
``qa_signoff``; text-only model providers (OpenAI-compatible endpoints,
Ollama) cannot call tools — they describe the intended actions instead of
executing them and degenerate into loops without ever producing a verdict
(observed live with gpt-4o-mini via a local Strata endpoint on
23.12.2026, two runs in a row).  These providers are now routed to the
agentic variant of the same model as the PRIMARY QA client.  Claude and the
CLI providers (Codex/Gemini) keep their existing routing.
"""

import pytest


OPENAI_COMPATIBLE_ALIASES = [
    "openai-compatible",
    "openai",
    "openai-api",
    "oai",
    "lm-studio",
    "lmstudio",
    "vllm",
    "openrouter",
    "together",
    "together-ai",
    "groq",
    "localai",
    "anyscale",
]


class TestAgenticQaReviewerRouting:
    def test_openai_compatible_routes_to_agentic_phase_qa(
        self, tmp_path, monkeypatch
    ) -> None:
        import qa.loop as loop

        sentinel = object()
        seen = {}

        def fake_get_provider(provider_name, phase, **kwargs):
            seen.update(provider_name=provider_name, phase=phase, **kwargs)
            return sentinel

        extra = {"model": "qwen4-test", "base_url": "http://x", "api_key": "k"}
        monkeypatch.setattr(loop, "get_provider", fake_get_provider)
        monkeypatch.setattr(
            loop, "get_provider_extra_kwargs", lambda p, m: dict(extra)
        )

        result = loop._create_qa_reviewer_provider(
            "openai-compatible",
            tmp_path,
            tmp_path / "spec",
            "openai-compatible:Strata:qwen4-test",
            None,
        )

        assert result is sentinel
        assert seen["provider_name"] == "openai-compatible"
        assert seen["phase"] == "qa"
        assert seen["working_dir"] == tmp_path
        assert seen["model"] == "qwen4-test"
        assert seen["base_url"] == "http://x"
        assert seen["api_key"] == "k"

    @pytest.mark.parametrize("alias", OPENAI_COMPATIBLE_ALIASES)
    def test_openai_compatible_aliases_route_to_agentic(
        self, tmp_path, monkeypatch, alias
    ) -> None:
        import qa.loop as loop

        sentinel = object()
        monkeypatch.setattr(loop, "get_provider", lambda *a, **kw: sentinel)
        monkeypatch.setattr(
            loop, "get_provider_extra_kwargs", lambda p, m: {"model": m}
        )

        result = loop._create_qa_reviewer_provider(
            alias, tmp_path, tmp_path / "spec", "some-model", None
        )

        assert result is sentinel

    def test_ollama_routes_to_agentic_with_stripped_prefix(
        self, tmp_path, monkeypatch
    ) -> None:
        import qa.loop as loop

        sentinel = object()
        seen = {}

        def fake_get_provider(provider_name, phase, **kwargs):
            seen.update(provider_name=provider_name, phase=phase, **kwargs)
            return sentinel

        monkeypatch.setattr(loop, "get_provider", fake_get_provider)

        result = loop._create_qa_reviewer_provider(
            "ollama", tmp_path, tmp_path / "spec", "ollama:llama3.2", None
        )

        assert result is sentinel
        assert seen["provider_name"] == "ollama"
        assert seen["phase"] == "qa"
        assert seen["working_dir"] == tmp_path
        # Agentic ollama expects the bare model tag (no provider prefix).
        assert seen["model"] == "llama3.2"

    def test_claude_routing_unchanged(self, tmp_path, monkeypatch) -> None:
        """Claude keeps the SDK client (it is already agentic)."""
        import qa.loop as loop

        sentinel = object()
        monkeypatch.setattr(
            loop, "get_qa_llm_provider", lambda *a, **kw: sentinel
        )

        def fail_get_provider(*a, **kw):
            raise AssertionError("Claude must not route through get_provider")

        monkeypatch.setattr(loop, "get_provider", fail_get_provider)

        result = loop._create_qa_reviewer_provider(
            "claude", tmp_path, tmp_path / "spec", "sonnet", None
        )

        assert result is sentinel

    @pytest.mark.parametrize("cli", ["codex", "gemini"])
    def test_cli_providers_keep_text_routing(self, tmp_path, monkeypatch, cli) -> None:
        """Codex/Gemini CLI providers drive CLIs with their own tool use;
        their QA routing is unchanged.
        """
        import qa.loop as loop

        sentinel = object()
        monkeypatch.setattr(
            loop, "get_qa_llm_provider", lambda *a, **kw: sentinel
        )

        def fail_get_provider(*a, **kw):
            raise AssertionError(f"{cli} must not route through get_provider")

        monkeypatch.setattr(loop, "get_provider", fail_get_provider)

        result = loop._create_qa_reviewer_provider(
            cli, tmp_path, tmp_path / "spec", f"{cli}-model", None
        )

        assert result is sentinel