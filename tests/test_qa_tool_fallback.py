"""
Tests for the QA tool-use fallback provider selection and chain.

Covers two things:

1. ``qa.reviewer._create_model_agentic_fallback`` — the Strata-only fix:
   when no Claude/Codex/Gemini CLI exists, the QA file update is delegated
   to the agentic variant of the same OpenAI-compatible (or Ollama)
   provider that produced the text-only analysis.

2. ``qa.reviewer._run_tool_fallback`` / ``_attempt_tool_fallback`` — the
   candidate chain: a CLI provider that is installed but fails at runtime
   (e.g. ``codex mcp-server`` removed in codex-cli 0.179.0) no longer
   blocks the chain; the next candidate — including the model-agentic one —
   is tried instead of giving up and escalating to human review.
"""

import json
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


# =============================================================================
# Fake tool-capable provider for the fallback-chain tests
# =============================================================================


class _EmptyAsyncIterator:
    """Async iterator yielding no messages.

    The fallback provider writes ``qa_signoff`` to disk (not through the
    response stream), so ``receive_response()`` legitimately yields nothing.
    """

    def __aiter__(self):
        return self

    async def __anext__(self):
        raise StopAsyncIteration


class FakeToolProvider:
    """Duck-typed tool-capable provider for fallback-chain tests.

    Mimics the subset of the provider interface that
    ``qa.reviewer._attempt_tool_fallback`` uses: async context manager,
    ``query()``, and ``receive_response()``.

    * ``signoff`` set and ``fail`` False → ``query()`` writes ``qa_signoff``
      into ``implementation_plan.json`` so the chain sees a successful
      sign-off.
    * ``fail`` True → ``query()`` raises, simulating a runtime crash such as
      ``codex mcp-server`` being removed in codex-cli 0.179.0.
    * ``signoff`` None and ``fail`` False → the provider runs without error
      but never writes a sign-off (the chain must treat that as a failure and
      move on to the next candidate).
    """

    def __init__(self, name, spec_dir, signoff=None, fail=False):
        self._name = name
        self._spec_dir = spec_dir
        self._signoff = signoff
        self._fail = fail
        self.query_count = 0

    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc):
        return False

    async def query(self, prompt):
        self.query_count += 1
        if self._fail:
            raise RuntimeError(f"{self._name}: simulated runtime failure")
        if self._signoff is not None:
            plan = {"qa_signoff": self._signoff}
            (self._spec_dir / "implementation_plan.json").write_text(
                json.dumps(plan), encoding="utf-8"
            )

    def receive_response(self):
        return _EmptyAsyncIterator()


# =============================================================================
# _run_tool_fallback candidate chain
# =============================================================================


class TestToolFallbackChain:
    """_run_tool_fallback must try candidates in order and switch on failure."""

    async def test_cli_runtime_failure_switches_to_agentic(
        self, tmp_path, monkeypatch
    ) -> None:
        """The core regression: a CLI that crashes at runtime must not block
        the chain — the model-agentic fallback is tried next."""
        import qa.reviewer as reviewer

        cli = FakeToolProvider("FakeCLI", tmp_path, signoff=None, fail=True)
        agentic = FakeToolProvider(
            "FakeAgentic", tmp_path, signoff={"status": "approved", "qa_session": 1}
        )
        monkeypatch.setattr(reviewer, "get_tool_fallback_provider", lambda **kw: cli)
        monkeypatch.setattr(
            reviewer, "_create_model_agentic_fallback", lambda model, project_dir: agentic
        )

        result = await reviewer._run_tool_fallback(
            qa_analysis="All acceptance criteria pass.",
            spec_dir=tmp_path,
            project_dir=tmp_path,
            qa_session=1,
            task_logger=None,
            model="openai-compatible:qwen4-test",
        )

        assert result is not None
        status, text = result
        assert status == "approved"
        assert text == "All acceptance criteria pass."
        assert cli.query_count == 1
        assert agentic.query_count == 1

    async def test_cli_success_short_circuits_chain(
        self, tmp_path, monkeypatch
    ) -> None:
        """When the first candidate succeeds, later candidates are not tried."""
        import qa.reviewer as reviewer

        cli = FakeToolProvider(
            "FakeCLI", tmp_path, signoff={"status": "rejected", "qa_session": 1}
        )
        agentic = FakeToolProvider(
            "FakeAgentic", tmp_path, signoff={"status": "approved"}
        )
        monkeypatch.setattr(reviewer, "get_tool_fallback_provider", lambda **kw: cli)
        monkeypatch.setattr(
            reviewer, "_create_model_agentic_fallback", lambda model, project_dir: agentic
        )

        result = await reviewer._run_tool_fallback(
            qa_analysis="Issues found.",
            spec_dir=tmp_path,
            project_dir=tmp_path,
            qa_session=1,
            task_logger=None,
            model="openai-compatible:qwen4-test",
        )

        assert result is not None
        assert result[0] == "rejected"
        assert cli.query_count == 1
        assert agentic.query_count == 0  # never reached

    async def test_cli_runs_but_writes_no_signoff_moves_to_next(
        self, tmp_path, monkeypatch
    ) -> None:
        """A provider that runs without error but writes no sign-off is a
        failure; the chain moves to the next candidate."""
        import qa.reviewer as reviewer

        cli = FakeToolProvider("FakeCLI", tmp_path, signoff=None, fail=False)
        agentic = FakeToolProvider(
            "FakeAgentic", tmp_path, signoff={"status": "approved"}
        )
        monkeypatch.setattr(reviewer, "get_tool_fallback_provider", lambda **kw: cli)
        monkeypatch.setattr(
            reviewer, "_create_model_agentic_fallback", lambda model, project_dir: agentic
        )

        result = await reviewer._run_tool_fallback(
            qa_analysis="text",
            spec_dir=tmp_path,
            project_dir=tmp_path,
            qa_session=1,
            task_logger=None,
            model="openai-compatible:qwen4-test",
        )

        assert result is not None
        assert result[0] == "approved"
        assert cli.query_count == 1
        assert agentic.query_count == 1

    async def test_all_candidates_fail_returns_none(
        self, tmp_path, monkeypatch
    ) -> None:
        """Every candidate failing yields None (escalate to human review)."""
        import qa.reviewer as reviewer

        cli = FakeToolProvider("FakeCLI", tmp_path, fail=True)
        agentic = FakeToolProvider("FakeAgentic", tmp_path, fail=True)
        monkeypatch.setattr(reviewer, "get_tool_fallback_provider", lambda **kw: cli)
        monkeypatch.setattr(
            reviewer, "_create_model_agentic_fallback", lambda model, project_dir: agentic
        )

        result = await reviewer._run_tool_fallback(
            qa_analysis="text",
            spec_dir=tmp_path,
            project_dir=tmp_path,
            qa_session=1,
            task_logger=None,
            model="openai-compatible:qwen4-test",
        )

        assert result is None
        assert cli.query_count == 1
        assert agentic.query_count == 1

    async def test_no_candidates_returns_none(self, tmp_path, monkeypatch) -> None:
        """With no CLI and no agentic fallback, return None (existing behavior)."""
        import qa.reviewer as reviewer

        monkeypatch.setattr(reviewer, "get_tool_fallback_provider", lambda **kw: None)
        monkeypatch.setattr(
            reviewer, "_create_model_agentic_fallback", lambda model, project_dir: None
        )

        result = await reviewer._run_tool_fallback(
            qa_analysis="text",
            spec_dir=tmp_path,
            project_dir=tmp_path,
            qa_session=1,
            task_logger=None,
            model=None,
        )

        assert result is None


# =============================================================================
# _attempt_tool_fallback helper
# =============================================================================


class TestAttemptToolFallbackHelper:
    """_attempt_tool_fallback returns the status string, or None on failure."""

    async def test_returns_status_on_success(self, tmp_path) -> None:
        from qa.reviewer import _attempt_tool_fallback

        provider = FakeToolProvider("Fake", tmp_path, signoff={"status": "approved"})
        status = await _attempt_tool_fallback(
            provider, fallback_prompt="p", spec_dir=tmp_path, task_logger=None
        )
        assert status == "approved"

    async def test_returns_none_on_exception(self, tmp_path) -> None:
        from qa.reviewer import _attempt_tool_fallback

        provider = FakeToolProvider("Fake", tmp_path, fail=True)
        status = await _attempt_tool_fallback(
            provider, fallback_prompt="p", spec_dir=tmp_path, task_logger=None
        )
        assert status is None

    async def test_returns_none_when_no_signoff_written(self, tmp_path) -> None:
        from qa.reviewer import _attempt_tool_fallback

        provider = FakeToolProvider("Fake", tmp_path, signoff=None)
        status = await _attempt_tool_fallback(
            provider, fallback_prompt="p", spec_dir=tmp_path, task_logger=None
        )
        assert status is None
