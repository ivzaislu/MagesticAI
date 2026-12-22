"""Regression tests: spec-creation phase model resolution.

During the live Windows E2E run (22.12.2026) the spec phase crashed with
``ModuleNotFoundError: claude_agent_sdk`` because ``spec_runner.py``
hardcoded ``--model sonnet`` as its argparse default. That forced the
Claude Agent SDK path on OpenAI-first installs even when the task
specified an ``openai:*`` model in ``task_metadata.json``.

Fix: ``spec_runner`` now resolves the spec-phase model through
``phase_config.resolve_spec_phase_model`` — the same priority every other
phase uses (CLI arg > task_metadata.json spec-phase config > OpenAI-first
default). These tests pin that priority and the OpenAI-first default.
"""

import json

from phase_config import (
    DEFAULT_PHASE_MODEL,
    resolve_model_id,
    resolve_spec_phase_model,
)


def _write_metadata(tmp_path, metadata: dict) -> None:
    (tmp_path / "task_metadata.json").write_text(json.dumps(metadata))


class TestResolveSpecPhaseModel:
    def test_cli_model_wins_over_metadata(self, tmp_path, monkeypatch) -> None:
        """Explicit --model still takes precedence (existing behavior)."""
        monkeypatch.delenv("ANTHROPIC_DEFAULT_SONNET_MODEL", raising=False)
        _write_metadata(tmp_path, {"model": "openai:gpt-4o-mini"})

        result = resolve_spec_phase_model("sonnet", str(tmp_path))

        assert result == resolve_model_id("sonnet")
        assert result.startswith("claude")

    def test_metadata_model_used_when_no_cli_arg(self, tmp_path) -> None:
        """The E2E case: task specifies an openai:* model, no CLI arg.

        Before the fix spec_runner defaulted to "sonnet" here and crashed
        with ModuleNotFoundError: claude_agent_sdk on OpenAI-first installs.
        """
        task_model = "openai:qwen4-35b-a3b-ud-q4_k_xl"
        _write_metadata(tmp_path, {"model": task_model})

        result = resolve_spec_phase_model(None, str(tmp_path))

        assert result == task_model

    def test_auto_profile_phase_models_spec(self, tmp_path) -> None:
        """Auto profile: phaseModels.spec wins over the single model."""
        _write_metadata(
            tmp_path,
            {
                "isAutoProfile": True,
                "phaseModels": {"spec": "openai:gpt-4o-mini", "coding": "openai:gpt-4o"},
                "model": "openai:should-not-be-used",
            },
        )

        result = resolve_spec_phase_model(None, str(tmp_path))

        assert result == "openai:gpt-4o-mini"

    def test_missing_spec_dir_falls_back_to_openai_default(self) -> None:
        """Interactive CLI before the spec exists: OpenAI-first default.

        Regression guard: the old hardcoded default was "sonnet" (Claude).
        """
        result = resolve_spec_phase_model(None, None)

        assert result == resolve_model_id(DEFAULT_PHASE_MODEL)
        assert result.startswith("openai:")

    def test_missing_metadata_in_spec_dir_falls_back_to_openai_default(
        self, tmp_path
    ) -> None:
        _write_metadata(tmp_path, {"requireReviewBeforeCoding": False})

        result = resolve_spec_phase_model(None, str(tmp_path))

        assert result.startswith("openai:")

    def test_shorthand_still_resolves(self, monkeypatch) -> None:
        """Shorthand resolution is untouched for explicit CLI choices."""
        monkeypatch.delenv("ANTHROPIC_DEFAULT_HAIKU_MODEL", raising=False)

        result = resolve_spec_phase_model("haiku", None)

        assert result == resolve_model_id("haiku")
        assert result.startswith("claude")
