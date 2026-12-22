"""
Tests for the OpenAI-path agent tools (WebFetch + build-state bridges).

Covers:
- tools.definitions: new schemas are registered
- tools.executor: WebFetch scheme guard + build-state bridge handlers
  (update_subtask_status, get_build_progress, record_gotcha,
  record_discovery) with and without a configured spec_dir
"""

import asyncio
import json
import sys
from pathlib import Path

import pytest

# Make ``tools``, ``providers``, ``security`` importable when running from
# apps/backend/ (flat layout, matching upstream test_*.py files).
BACKEND_DIR = Path(__file__).resolve().parent
if str(BACKEND_DIR) not in sys.path:
    sys.path.insert(0, str(BACKEND_DIR))

from tools.definitions import get_tool_definitions  # noqa: E402
from tools.executor import ToolExecutor  # noqa: E402

# ---------------------------------------------------------------------------
# Definitions
# ---------------------------------------------------------------------------


def test_new_tools_are_registered():
    names = {d["function"]["name"] for d in get_tool_definitions()}
    for expected in (
        "WebFetch",
        "update_subtask_status",
        "get_build_progress",
        "record_gotcha",
        "record_discovery",
    ):
        assert expected in names


def test_default_tool_names_include_bridges():
    from providers.openai_compatible_agentic import _DEFAULT_TOOL_NAMES

    assert "WebFetch" in _DEFAULT_TOOL_NAMES
    assert "update_subtask_status" in _DEFAULT_TOOL_NAMES
    assert "get_build_progress" in _DEFAULT_TOOL_NAMES


# ---------------------------------------------------------------------------
# Fixtures
# ---------------------------------------------------------------------------


@pytest.fixture
def project(tmp_path: Path) -> Path:
    d = tmp_path / "project"
    d.mkdir()
    return d


@pytest.fixture
def spec(project: Path) -> Path:
    d = project / ".openmagic-ai" / "specs" / "001-test"
    d.mkdir(parents=True)
    return d


def write_plan(spec_dir: Path) -> dict:
    plan = {
        "phases": [
            {
                "id": "1",
                "name": "Phase one",
                "subtasks": [
                    {"id": "1.1", "status": "completed", "description": "First"},
                    {"id": "1.2", "status": "pending", "description": "Second"},
                    {"id": "ci-fix-1", "status": "failed", "description": "CI"},
                ],
            }
        ]
    }
    (spec_dir / "implementation_plan.json").write_text(json.dumps(plan), encoding="utf-8")
    return plan


# ---------------------------------------------------------------------------
# update_subtask_status
# ---------------------------------------------------------------------------


def test_update_subtask_status_happy_path(project, spec):
    write_plan(spec)
    executor = ToolExecutor(working_dir=project, spec_dir=spec)

    result = asyncio.run(
        executor.execute(
            "update_subtask_status",
            {"subtask_id": "1.2", "status": "completed", "notes": "done"},
        )
    )
    assert not result.is_error
    assert "1.2" in result.content

    plan = json.loads((spec / "implementation_plan.json").read_text(encoding="utf-8"))
    sub = plan["phases"][0]["subtasks"][1]
    assert sub["status"] == "completed"
    assert sub["notes"] == "done"
    assert "updated_at" in sub


def test_update_subtask_status_invalid_status(project, spec):
    write_plan(spec)
    executor = ToolExecutor(working_dir=project, spec_dir=spec)
    result = asyncio.run(
        executor.execute("update_subtask_status", {"subtask_id": "1.1", "status": "bogus"})
    )
    assert result.is_error
    assert "Invalid status" in result.content


def test_update_subtask_status_unknown_subtask(project, spec):
    write_plan(spec)
    executor = ToolExecutor(working_dir=project, spec_dir=spec)
    result = asyncio.run(
        executor.execute("update_subtask_status", {"subtask_id": "9.9", "status": "completed"})
    )
    assert result.is_error
    assert "not found" in result.content


def test_update_subtask_status_without_spec_dir(project):
    executor = ToolExecutor(working_dir=project)
    result = asyncio.run(
        executor.execute("update_subtask_status", {"subtask_id": "1.1", "status": "completed"})
    )
    assert result.is_error
    assert "spec directory not configured" in result.content


# ---------------------------------------------------------------------------
# get_build_progress
# ---------------------------------------------------------------------------


def test_get_build_progress_summarises(project, spec):
    write_plan(spec)
    executor = ToolExecutor(working_dir=project, spec_dir=spec)
    result = asyncio.run(executor.execute("get_build_progress", {}))
    assert not result.is_error
    assert "1/3 subtasks" in result.content
    assert "Failed: 1" in result.content
    assert "Pending: 1" in result.content


def test_get_build_progress_next_subtask(project, spec):
    write_plan(spec)
    executor = ToolExecutor(working_dir=project, spec_dir=spec)
    result = asyncio.run(executor.execute("get_build_progress", {}))
    assert "Next subtask to work on" in result.content
    assert "1.2" in result.content


def test_get_build_progress_no_plan(project, spec):
    executor = ToolExecutor(working_dir=project, spec_dir=spec)
    result = asyncio.run(executor.execute("get_build_progress", {}))
    assert result.is_error
    assert "No implementation plan" in result.content


def test_get_build_progress_without_spec_dir(project):
    executor = ToolExecutor(working_dir=project)
    result = asyncio.run(executor.execute("get_build_progress", {}))
    assert result.is_error


# ---------------------------------------------------------------------------
# record_gotcha / record_discovery
# ---------------------------------------------------------------------------


def test_record_gotcha_creates_file(project, spec):
    executor = ToolExecutor(working_dir=project, spec_dir=spec)
    result = asyncio.run(
        executor.execute(
            "record_gotcha",
            {"gotcha": "Gradle daemon needs JAVA_HOME", "context": "builds"},
        )
    )
    assert not result.is_error
    gotchas = (spec / "memory" / "gotchas.md").read_text(encoding="utf-8")
    assert "Gradle daemon needs JAVA_HOME" in gotchas
    assert "_Context: builds_" in gotchas
    assert gotchas.startswith("# Gotchas & Pitfalls")


def test_record_discovery_updates_map(project, spec):
    executor = ToolExecutor(working_dir=project, spec_dir=spec)
    result = asyncio.run(
        executor.execute(
            "record_discovery",
            {"file_path": "src/core/CatalogQuery.kt", "description": "hot path filter"},
        )
    )
    assert not result.is_error
    codebase = json.loads(
        (spec / "memory" / "codebase_map.json").read_text(encoding="utf-8")
    )
    entry = codebase["discovered_files"]["src/core/CatalogQuery.kt"]
    assert entry["description"] == "hot path filter"
    assert entry["category"] == "general"
    assert entry["discovered_at"]


def test_record_tools_without_spec_dir(project):
    executor = ToolExecutor(working_dir=project)
    r1 = asyncio.run(executor.execute("record_gotcha", {"gotcha": "x"}))
    r2 = asyncio.run(
        executor.execute("record_discovery", {"file_path": "a", "description": "b"})
    )
    assert r1.is_error and r2.is_error


# ---------------------------------------------------------------------------
# WebFetch
# ---------------------------------------------------------------------------


def test_web_fetch_rejects_non_http_scheme(project):
    executor = ToolExecutor(working_dir=project)
    result = asyncio.run(executor.execute("WebFetch", {"url": "ftp://example.com/x"}))
    assert result.is_error
    assert "http/https" in result.content


def test_web_fetch_rejects_file_scheme(project):
    executor = ToolExecutor(working_dir=project)
    result = asyncio.run(executor.execute("WebFetch", {"url": "file:///etc/passwd"}))
    assert result.is_error


def test_web_fetch_missing_required_url(project):
    executor = ToolExecutor(working_dir=project)
    result = asyncio.run(executor.execute("WebFetch", {}))
    assert result.is_error
    assert "missing required keys" in result.content


def test_web_fetch_live_html(project):
    """Live smoke test: fetch a tiny stable page. Skipped without network."""
    import urllib.request

    try:
        urllib.request.urlopen("https://example.com", timeout=5).read(64)
    except Exception:
        pytest.skip("no network access")

    executor = ToolExecutor(working_dir=project)
    result = asyncio.run(executor.execute("WebFetch", {"url": "https://example.com"}))
    assert not result.is_error
    # example.com copy changed over the years; assert on evergreen fragments
    assert "domain" in result.content.lower()


# ---------------------------------------------------------------------------
# Factory plumbing
# ---------------------------------------------------------------------------


def test_factory_passes_working_and_spec_dir_for_agentic_openai(monkeypatch, tmp_path):
    """create_llm_client must forward working_dir + spec_dir to the agentic
    openai-compatible provider (regression: they used to be dropped)."""
    from providers import factory

    captured: dict = {}

    class _FakeProvider:
        def __init__(self, **kwargs):
            captured.update(kwargs)

    monkeypatch.setattr(factory, "get_provider", lambda name, phase, **kw: _FakeProvider(**kw))

    project = tmp_path / "proj"
    spec = project / ".openmagic-ai" / "specs" / "001"
    project.mkdir(parents=True)
    spec.mkdir(parents=True)

    factory.create_llm_client(
        project_dir=project,
        spec_dir=spec,
        model="openai:gpt-4o-mini",
        phase="coding",
    )

    assert captured.get("working_dir") == project
    assert captured.get("spec_dir") == spec


def test_factory_text_only_openai_gets_no_working_dir(monkeypatch, tmp_path):
    from providers import factory

    captured: dict = {}

    class _FakeProvider:
        def __init__(self, **kwargs):
            captured.update(kwargs)

    monkeypatch.setattr(factory, "get_provider", lambda name, phase, **kw: _FakeProvider(**kw))

    project = tmp_path / "proj"
    project.mkdir()

    factory.create_llm_client(project_dir=project, model="openai:gpt-4o-mini", phase="qa_text")

    assert "working_dir" not in captured
    assert "spec_dir" not in captured
