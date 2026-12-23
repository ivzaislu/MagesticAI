"""
Tests for QA sign-off session freshness.

Covers the stale sign-off read-back fix from the 23.12.2026 apimaker live
investigation (``qa.reviewer.run_qa_agent_session``).

``get_qa_signoff_status`` returns whatever ``qa_signoff`` is in the plan
file, without checking which session wrote it.  When a text-only QA
provider could not write its own sign-off, a sign-off left by a PREVIOUS
iteration masqueraded as the current session's verdict: the tool-fallback
branch was skipped entirely and the stale issues fed the recurring-issue
escalation (observed live on 23.12.2026, second apimaker run).  The
reviewer must now only trust a sign-off whose ``qa_session`` matches the
session being run.
"""

import json
from pathlib import Path

import pytest


# =============================================================================
# Helpers (stubs mirroring the Claude-SDK message shape)
# =============================================================================


class TextBlock:
    """Block whose class name is checked by the reviewer message loop."""

    def __init__(self, text: str) -> None:
        self.text = text


class AssistantMessage:
    """Message whose class name is checked by the reviewer message loop."""

    def __init__(self, text: str) -> None:
        self.content = [TextBlock(text)]


class FakeTextClient:
    """Text-only provider stub: emits analysis text, uses no tools, writes
    nothing to disk (the degenerate-loop provider behaviour)."""

    def __init__(self, text: str) -> None:
        self._text = text
        self.queries: list[str] = []

    async def query(self, prompt: str) -> None:
        self.queries.append(prompt)

    def receive_response(self):
        async def gen():
            yield AssistantMessage(self._text)

        return gen()


def write_plan(spec_dir: Path, qa_signoff: dict | None) -> None:
    plan = {"subtasks": []}
    if qa_signoff is not None:
        plan["qa_signoff"] = qa_signoff
    (spec_dir / "implementation_plan.json").write_text(
        json.dumps(plan), encoding="utf-8"
    )


@pytest.fixture
def qa_env(monkeypatch, tmp_path):
    """Patch the heavy reviewer dependencies; return (spec_dir, project_dir)."""
    import qa.reviewer as reviewer

    spec_dir = tmp_path / "spec"
    project_dir = tmp_path / "project"
    spec_dir.mkdir()
    project_dir.mkdir()

    monkeypatch.setattr(reviewer, "get_task_logger", lambda spec_dir: None)
    monkeypatch.setattr(
        reviewer, "get_qa_reviewer_prompt", lambda spec_dir, project_dir: "QA prompt"
    )

    async def _no_graphiti(*args, **kwargs):
        return None

    async def _no_memory(*args, **kwargs):
        return None

    monkeypatch.setattr(reviewer, "get_graphiti_context", _no_graphiti)
    monkeypatch.setattr(reviewer, "save_session_memory", _no_memory)

    return spec_dir, project_dir


# =============================================================================
# Stale sign-off freshness check in run_qa_agent_session
# =============================================================================


class TestSignoffSessionFreshness:
    async def test_stale_rejected_signoff_does_not_short_circuit(
        self, qa_env, monkeypatch
    ) -> None:
        """A rejected sign-off from session 1 must NOT be reported as the
        verdict of session 2 — the tool-fallback branch has to run instead.
        """
        import qa.reviewer as reviewer

        spec_dir, project_dir = qa_env
        write_plan(
            spec_dir,
            {
                "status": "rejected",
                "qa_session": 1,
                "issues_found": [{"title": "stale issue", "type": "bug"}],
            },
        )

        calls = []

        async def fake_fallback(qa_analysis, sd, pd, session, task_logger, model=None):
            calls.append({"session": session, "analysis": qa_analysis})
            return ("approved", "fallback text")

        monkeypatch.setattr(reviewer, "_run_tool_fallback", fake_fallback)

        status, text = await reviewer.run_qa_agent_session(
            FakeTextClient("I reviewed the code. All good."),
            project_dir,
            spec_dir,
            qa_session=2,
            max_iterations=10,
        )

        assert calls, "tool fallback must be attempted when sign-off is stale"
        assert calls[0]["session"] == 2
        assert status == "approved"
        assert text == "fallback text"

    async def test_fresh_signoff_is_trusted(self, qa_env, monkeypatch) -> None:
        """A sign-off written by THIS session is honoured as-is; no fallback."""
        import qa.reviewer as reviewer

        spec_dir, project_dir = qa_env
        write_plan(
            spec_dir,
            {
                "status": "rejected",
                "qa_session": 2,
                "issues_found": [{"title": "real issue", "type": "bug"}],
            },
        )

        async def fail_fallback(*args, **kwargs):
            raise AssertionError("fallback must not run for a fresh sign-off")

        monkeypatch.setattr(reviewer, "_run_tool_fallback", fail_fallback)

        status, _text = await reviewer.run_qa_agent_session(
            FakeTextClient("analysis"),
            project_dir,
            spec_dir,
            qa_session=2,
            max_iterations=10,
        )

        assert status == "rejected"

    async def test_stale_approved_signoff_is_not_trusted(
        self, qa_env, monkeypatch
    ) -> None:
        """A stale 'approved' sign-off must not pass QA either — with no
        fallback available the session reports an error, not approval.
        """
        import qa.reviewer as reviewer

        spec_dir, project_dir = qa_env
        write_plan(spec_dir, {"status": "approved", "qa_session": 1})

        monkeypatch.setattr(
            reviewer, "get_tool_fallback_provider", lambda **kw: None
        )
        monkeypatch.setattr(
            reviewer, "_create_model_agentic_fallback", lambda model, project_dir: None
        )

        status, _text = await reviewer.run_qa_agent_session(
            FakeTextClient("analysis"),
            project_dir,
            spec_dir,
            qa_session=2,
            max_iterations=10,
        )

        assert status == "error"

    @pytest.mark.parametrize(
        "signoff",
        [
            {"status": "rejected", "issues_found": []},  # no qa_session key
            {"status": "rejected", "qa_session": None},
            {"status": "rejected", "qa_session": "not-a-number"},
        ],
    )
    async def test_signoff_without_matching_session_is_stale(
        self, qa_env, monkeypatch, signoff
    ) -> None:
        """Missing/garbage ``qa_session`` is treated as stale (fail-safe)."""
        import qa.reviewer as reviewer

        spec_dir, project_dir = qa_env
        write_plan(spec_dir, signoff)

        called = []

        async def fake_fallback(qa_analysis, sd, pd, session, task_logger, model=None):
            called.append(session)
            return None  # no fallback available either

        monkeypatch.setattr(reviewer, "_run_tool_fallback", fake_fallback)

        status, _text = await reviewer.run_qa_agent_session(
            FakeTextClient("analysis"),
            project_dir,
            spec_dir,
            qa_session=2,
            max_iterations=10,
        )

        assert called == [2]
        assert status == "error"

    async def test_stale_signoff_with_real_fallback_chain(
        self, qa_env, monkeypatch
    ) -> None:
        """End-to-end shape of the 23.12.2026 incident: stale rejected
        sign-off + text-only provider + working agentic fallback provider →
        the fallback writes a fresh sign-off and its verdict wins.
        """
        import qa.reviewer as reviewer

        class _EmptyAsyncIterator:
            def __aiter__(self):
                return self

            async def __anext__(self):
                raise StopAsyncIteration

        class FakeAgenticProvider:
            """Tool-capable fallback stub: writes a fresh qa_signoff into
            the plan file (spec_dir) the reviewer reads back."""

            def __init__(self, spec_dir: Path, signoff: dict) -> None:
                self._spec_dir = spec_dir
                self._signoff = signoff

            async def __aenter__(self):
                return self

            async def __aexit__(self, *exc):
                return False

            async def query(self, prompt: str) -> None:
                (self._spec_dir / "implementation_plan.json").write_text(
                    json.dumps({"qa_signoff": self._signoff}), encoding="utf-8"
                )

            def receive_response(self):
                return _EmptyAsyncIterator()

        spec_dir, project_dir = qa_env
        write_plan(
            spec_dir,
            {
                "status": "rejected",
                "qa_session": 1,
                "issues_found": [{"title": "stale issue", "type": "bug"}],
            },
        )

        agentic = FakeAgenticProvider(
            spec_dir, {"status": "approved", "qa_session": 2}
        )
        monkeypatch.setattr(reviewer, "get_tool_fallback_provider", lambda **kw: None)
        monkeypatch.setattr(
            reviewer, "_create_model_agentic_fallback", lambda model, project_dir: agentic
        )

        status, _text = await reviewer.run_qa_agent_session(
            FakeTextClient("I am stuck in a degenerate loop..."),
            project_dir,
            spec_dir,
            qa_session=2,
            max_iterations=10,
            model="openai-compatible:Strata:qwen4-test",
        )

        assert status == "approved"