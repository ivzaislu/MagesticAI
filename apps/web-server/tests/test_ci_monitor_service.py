"""Unit tests for the CI feedback monitor service (pure helpers + discovery)."""

import json
import sys
from pathlib import Path

import pytest

# Ensure the server package is importable when tests run from repository root
PROJECT_ROOT = Path(__file__).resolve().parents[1]
if str(PROJECT_ROOT) not in sys.path:
    sys.path.append(str(PROJECT_ROOT))

from server.services.ci_monitor_service import (  # noqa: E402
    FINISHED_PLAN_STATUSES,
    CIMonitorService,
    WatchTarget,
    append_ci_subtask,
    default_state,
    extract_failure_lines,
    failing_checks,
    normalize_bucket,
    parse_pr_url,
    pending_checks,
    run_to_check,
    should_notify_green,
    should_react,
)


# ---------------------------------------------------------------------------
# extract_failure_lines (raw CI log -> failure-relevant extract)
# ---------------------------------------------------------------------------


def _gradle_like_log() -> str:
    """Reproduce the shape of a Gradle test-failure log: the assertion is
    mid-log, the tail is stack-trace noise (this is exactly what bit the
    first CI-fix round: the plain tail had no assertion at all)."""
    lines = [f"line {i} gradle noise before" for i in range(200)]
    lines += [
        "unit-tests\tCompile and run tests\t2026-12-21T22:30:10Z "
        "> Task :core:testUnitTest FAILED",
        "unit-tests\tCompile and run tests\t2026-12-21T22:30:11Z "
        "HotPathEquivalenceTest > channels zero rows FAILED",
        "unit-tests\tCompile and run tests\t2026-12-21T22:30:11Z "
        "    org.opentest4j.AssertionFailedError: expected: <0> but was: <3>",
        "unit-tests\tCompile and run tests\t2026-12-21T22:30:11Z "
        "\tat app.lunatv.core.CatalogQueryPolicy.channels(CatalogQuery.kt:41)",
        "unit-tests\tCompile and run tests\t2026-12-21T22:30:11Z "
        "\tat app.lunatv.core.HotPathEquivalenceTest.channels(CatalogQueryTest.kt:55)",
    ]
    lines += [f"unit-tests\tstack trace noise\tat org.gradle.internal.x{i}()" for i in range(300)]
    lines += [
        "unit-tests\tBUILD FAILED in 1m 16s",
        "unit-tests\t##[error]Process completed with exit code 1.",
    ]
    return "\n".join(lines)


def test_extract_failure_lines_finds_mid_log_assertion():
    extract = extract_failure_lines(_gradle_like_log())
    assert "HotPathEquivalenceTest > channels zero rows FAILED" in extract
    assert "expected: <0> but was: <3>" in extract
    # stack-trace noise must not dominate
    assert "org.gradle.internal.x" not in extract
    assert len(extract) <= 5_000 + 100


def test_extract_failure_lines_falls_back_to_tail():
    plain = "\n".join(f"some log line {i}" for i in range(500))
    extract = extract_failure_lines(plain)
    assert "some log line 499" in extract
    assert len(extract.splitlines()) <= 80


def test_extract_failure_lines_strips_gh_debug_noise():
    log = (
        "* Request at 2026-12-22 10:22:47 +0100 CET\n"
        "* Request to https://api.github.com/repos/x/y/actions/runs/1\n"
        "TestX > y FAILED\n"
        "AssertionError: nope\n"
    )
    extract = extract_failure_lines(log)
    assert "FAILED" in extract
    assert "* Request" not in extract


def test_extract_failure_lines_catches_kotlin_compile_errors():
    """Kotlin compiler errors carry a GH Actions line prefix, so '^e: '
    missed them - the round-2 feedback had 'Compilation error. See log'
    but none of the actual 'e: ...Unresolved reference' lines."""
    log = "\n".join(
        [
            "> Task :app:compileDebugUnitTestKotlin FAILED",
            "unit-tests\tCompile and run tests (no APK)\t2026-12-22T09:46:16.4211818Z "
            "e: file:///home/runner/work/x/XTest.kt:45:9 Unresolved reference 'runCurrent'.",
            "unit-tests\tCompile and run tests (no APK)\t2026-12-22T09:46:16.4215169Z "
            "e: file:///home/runner/work/x/XTest.kt:49:9 Unresolved reference 'runCurrent'.",
            "* What went wrong:",
            "BUILD FAILED in 1m 44s",
        ]
    )
    extract = extract_failure_lines(log)
    assert "XTest.kt:45:9" in extract
    assert "Unresolved reference 'runCurrent'" in extract


# ---------------------------------------------------------------------------
# run_to_check (gh run list -> internal check shape)
# ---------------------------------------------------------------------------


def test_run_to_check_mapping():
    assert run_to_check({"name": "unit", "status": "completed", "conclusion": "success", "url": "u1"}) == {
        "name": "unit",
        "bucket": "pass",
        "link": "u1",
    }
    assert run_to_check({"name": "unit", "status": "completed", "conclusion": "failure"})["bucket"] == "fail"
    assert run_to_check({"name": "unit", "status": "completed", "conclusion": "timed_out"})["bucket"] == "fail"
    assert run_to_check({"name": "unit", "status": "completed", "conclusion": "neutral"})["bucket"] == "pass"
    assert run_to_check({"name": "unit", "status": "completed", "conclusion": "skipped"})["bucket"] == "skipped"
    assert run_to_check({"name": "unit", "status": "in_progress", "conclusion": None})["bucket"] == "pending"
    assert run_to_check({"name": "unit", "status": "queued", "conclusion": None})["bucket"] == "pending"
    # completed without conclusion -> fail (safe default)
    assert run_to_check({"name": "unit", "status": "completed", "conclusion": None})["bucket"] == "fail"
    # name fallback to workflow
    assert run_to_check({"workflow": "CI", "status": "completed", "conclusion": "success"})["name"] == "CI"


def test_run_to_check_feeds_failing_helpers():
    runs = [
        {"name": "Kotlin unit tests", "status": "completed", "conclusion": "failure", "url": "https://github.com/o/r/actions/runs/1"},
        {"name": "ffmpeg-audio", "status": "completed", "conclusion": "success", "url": "https://github.com/o/r/actions/runs/2"},
        {"name": "lint", "status": "in_progress", "conclusion": None, "url": "https://github.com/o/r/actions/runs/3"},
    ]
    checks = [run_to_check(r) for r in runs]
    assert [c["name"] for c in failing_checks(checks)] == ["Kotlin unit tests"]
    assert [c["name"] for c in pending_checks(checks)] == ["lint"]


# ---------------------------------------------------------------------------
# parse_pr_url
# ---------------------------------------------------------------------------


def test_parse_pr_url_https():
    assert parse_pr_url("https://github.com/owner/repo/pull/123") == ("owner/repo", 123)


def test_parse_pr_url_git_ssh():
    assert parse_pr_url("git@github.com:owner/repo.git") is None  # no /pull/ part
    # A PR URL embedded with ssh-style host is unusual; https form is the norm.


def test_parse_pr_url_invalid():
    assert parse_pr_url("") is None
    assert parse_pr_url("https://gitlab.com/owner/repo/pull/1") is None
    assert parse_pr_url("https://github.com/owner/repo") is None


# ---------------------------------------------------------------------------
# normalize_bucket
# ---------------------------------------------------------------------------


def test_normalize_bucket_prefers_bucket_field():
    assert normalize_bucket({"bucket": "fail", "state": "SUCCESS"}) == "fail"
    assert normalize_bucket({"bucket": "pass"}) == "pass"
    assert normalize_bucket({"bucket": "pending"}) == "pending"
    assert normalize_bucket({"bucket": "skipped"}) == "skipped"


def test_normalize_bucket_state_fallback():
    assert normalize_bucket({"state": "SUCCESS"}) == "pass"
    assert normalize_bucket({"state": "NEUTRAL"}) == "pass"
    assert normalize_bucket({"state": "SKIPPED"}) == "skipped"
    assert normalize_bucket({"state": "FAILURE"}) == "fail"
    assert normalize_bucket({"state": "TIMED_OUT"}) == "fail"
    assert normalize_bucket({"state": "CANCELLED"}) == "fail"
    assert normalize_bucket({"state": "IN_PROGRESS"}) == "pending"
    assert normalize_bucket({}) == "pending"


def test_failing_and_pending_checks():
    checks = [
        {"name": "a", "bucket": "fail"},
        {"name": "b", "bucket": "pass"},
        {"name": "c", "state": "PENDING"},
    ]
    assert [c["name"] for c in failing_checks(checks)] == ["a"]
    assert [c["name"] for c in pending_checks(checks)] == ["c"]


# ---------------------------------------------------------------------------
# should_react / should_notify_green
# ---------------------------------------------------------------------------

FAILING = [{"name": "unit-tests", "bucket": "fail"}]
GREEN = [{"name": "unit-tests", "bucket": "pass"}]


def test_should_react_on_fresh_failure():
    state = default_state()
    assert should_react(FAILING, state, "sha1", max_rounds=2) is True


def test_should_not_react_twice_for_same_sha():
    state = default_state()
    state["reacted_shas"] = ["sha1"]
    assert should_react(FAILING, state, "sha1", max_rounds=2) is False
    assert should_react(FAILING, state, "sha2", max_rounds=2) is True


def test_should_not_react_beyond_max_rounds():
    state = default_state()
    state["fix_rounds"] = 2
    assert should_react(FAILING, state, "sha9", max_rounds=2) is False


def test_should_not_react_on_green_or_missing_data():
    state = default_state()
    assert should_react(GREEN, state, "sha1", max_rounds=2) is False
    assert should_react([], state, "sha1", max_rounds=2) is False
    assert should_react(FAILING, state, None, max_rounds=2) is False


def test_should_notify_green_only_after_failures():
    state = default_state()
    assert should_notify_green(GREEN, state, "sha1") is False

    state["reacted_shas"] = ["sha1"]
    assert should_notify_green(GREEN, state, "sha1") is True
    # Announced already -> no repeat
    state["last_green_sha"] = "sha1"
    assert should_notify_green(GREEN, state, "sha1") is False
    # Still pending checks -> not green yet
    state["last_green_sha"] = None
    assert should_notify_green(GREEN + [{"name": "x", "bucket": "pending"}], state, "sha1") is False


# ---------------------------------------------------------------------------
# append_ci_subtask
# ---------------------------------------------------------------------------


def test_append_ci_subtask_adds_pending_subtask_to_last_phase():
    plan = {"phases": [{"id": "1", "name": "P1", "subtasks": [{"id": "1.1", "status": "completed"}]}]}
    append_ci_subtask(plan, 1, ["unit-tests"])
    subtasks = plan["phases"][-1]["subtasks"]
    assert len(subtasks) == 2
    ci = subtasks[-1]
    assert ci["id"] == "ci-fix-1"
    assert ci["status"] == "pending"
    assert ci["depends_on"] == []
    assert "unit-tests" in ci["title"]
    assert "ci_feedback.md" in ci["description"]


def test_append_ci_subtask_is_idempotent_per_round():
    plan = {"phases": [{"id": "1", "subtasks": []}]}
    append_ci_subtask(plan, 1, ["a"])
    append_ci_subtask(plan, 1, ["a"])
    assert len(plan["phases"][-1]["subtasks"]) == 1


def test_append_ci_subtask_creates_phase_when_plan_empty():
    plan = {"phases": []}
    append_ci_subtask(plan, 2, [])
    assert len(plan["phases"]) == 1
    assert plan["phases"][0]["subtasks"][0]["id"] == "ci-fix-2"


def test_append_ci_subtask_supersedes_failed_rounds():
    """A fresh round replaces previously failed ci-fix subtasks."""
    plan = {
        "phases": [
            {
                "id": "1",
                "subtasks": [
                    {"id": "1.1", "status": "completed"},
                    {"id": "ci-fix-1", "status": "failed"},
                ],
            }
        ]
    }
    append_ci_subtask(plan, 2, ["unit"])
    ids = [(s["id"], s["status"]) for s in plan["phases"][-1]["subtasks"]]
    assert ("ci-fix-1", "failed") not in ids
    assert ("ci-fix-2", "pending") in ids
    assert ("1.1", "completed") in ids


def test_append_ci_subtask_replaces_failed_same_id():
    """A failed ci-fix-1 does not block re-adding a fresh pending ci-fix-1.

    Regression: the idempotency check used to run before superseding, so a
    failed subtask with the same id made the append a silent no-op and the
    resumed agent had nothing to work on.
    """
    plan = {
        "phases": [
            {"id": "1", "subtasks": [{"id": "ci-fix-1", "status": "failed"}]}
        ]
    }
    append_ci_subtask(plan, 1, ["unit"])
    subtasks = plan["phases"][-1]["subtasks"]
    assert len(subtasks) == 1
    assert subtasks[0]["id"] == "ci-fix-1"
    assert subtasks[0]["status"] == "pending"


def test_append_ci_subtask_keeps_non_failed_ci_fix_rounds():
    """Completed/in-progress ci-fix subtasks from earlier rounds stay."""
    plan = {
        "phases": [
            {"id": "1", "subtasks": [{"id": "ci-fix-1", "status": "completed"}]}
        ]
    }
    append_ci_subtask(plan, 2, ["unit"])
    ids = [s["id"] for s in plan["phases"][-1]["subtasks"]]
    assert ids == ["ci-fix-1", "ci-fix-2"]


def test_append_ci_subtask_description_forbids_network_log_fetch():
    plan = {"phases": [{"id": "1", "subtasks": []}]}
    append_ci_subtask(plan, 1, ["unit"])
    desc = plan["phases"][-1]["subtasks"][0]["description"]
    assert "Do NOT download" in desc
    assert "curl/gh" in desc
    assert "read that file FIRST" in desc


# ---------------------------------------------------------------------------
# discovery
# ---------------------------------------------------------------------------


def _make_spec(project: Path, spec_id: str, metadata: dict, plan_status: str | None) -> None:
    spec_dir = project / ".openmagic-ai" / "specs" / spec_id
    spec_dir.mkdir(parents=True)
    (spec_dir / "requirements.json").write_text(json.dumps({"metadata": metadata}))
    if plan_status is not None:
        (spec_dir / "implementation_plan.json").write_text(json.dumps({"status": plan_status}))


def test_discover_finds_finished_task_with_pr(monkeypatch, tmp_path):
    project = tmp_path / "proj"
    _make_spec(
        project,
        "005-x",
        {"githubPrNumber": 6, "githubPrUrl": "https://github.com/o/r/pull/6"},
        "human_review",
    )
    monkeypatch.setattr(
        "server.routes.projects.load_projects",
        lambda: {"pid1": {"path": str(project)}},
    )
    service = CIMonitorService()
    targets = service._discover()
    assert len(targets) == 1
    t = targets[0]
    assert t.task_id == "pid1:005-x"
    assert t.pr_number == 6
    assert t.repo == "o/r"
    assert t.spec_dir == project / ".openmagic-ai" / "specs" / "005-x"
    assert t.worktree_dir == project / ".openmagic-ai" / "worktrees" / "tasks" / "005-x"


def test_discover_ignores_running_task_and_missing_pr(monkeypatch, tmp_path):
    project = tmp_path / "proj"
    # Running task (status not finished) -> ignored
    _make_spec(project, "run", {"githubPrNumber": 1, "githubPrUrl": "https://github.com/o/r/pull/1"}, "in_progress")
    # Finished but no PR -> ignored
    _make_spec(project, "nopr", {}, "human_review")
    # Finished with PR -> watched
    _make_spec(project, "done", {"githubPrNumber": 2, "githubPrUrl": "https://github.com/o/r/pull/2"}, "completed")
    monkeypatch.setattr(
        "server.routes.projects.load_projects",
        lambda: {"pid": {"path": str(project)}},
    )
    service = CIMonitorService()
    targets = service._discover()
    assert [t.spec_id for t in targets] == ["done"]


def test_discover_all_finished_statuses_counted(monkeypatch, tmp_path):
    project = tmp_path / "proj"
    for i, status in enumerate(sorted(FINISHED_PLAN_STATUSES), start=1):
        _make_spec(
            project,
            f"s{i}",
            {"githubPrNumber": i, "githubPrUrl": f"https://github.com/o/r/pull/{i}"},
            status,
        )
    monkeypatch.setattr("server.routes.projects.load_projects", lambda: {"pid": {"path": str(project)}})
    service = CIMonitorService()
    assert len(service._discover()) == len(FINISHED_PLAN_STATUSES)


def test_build_target_requires_matching_pr_url(monkeypatch, tmp_path):
    project = tmp_path / "proj"
    spec_dir = project / ".openmagic-ai" / "specs" / "bad"
    spec_dir.mkdir(parents=True)
    (spec_dir / "requirements.json").write_text(
        json.dumps({"metadata": {"githubPrNumber": 6, "githubPrUrl": "not-a-url"}})
    )
    (spec_dir / "implementation_plan.json").write_text(json.dumps({"status": "human_review"}))
    service = CIMonitorService()
    assert service._build_target("pid", spec_dir) is None


# ---------------------------------------------------------------------------
# state + feedback file
# ---------------------------------------------------------------------------


def test_state_roundtrip(tmp_path):
    service = CIMonitorService()
    state = service._load_state(tmp_path)
    assert state == default_state()
    state["fix_rounds"] = 1
    service._save_state(tmp_path, state)
    loaded = service._load_state(tmp_path)
    assert loaded["fix_rounds"] == 1


def test_build_feedback_md_contains_key_facts():
    target = WatchTarget(
        task_id="pid:spec",
        project_id="pid",
        project_path=Path("/p"),
        spec_id="spec",
        pr_number=6,
        repo="o/r",
    )
    failed = [{"name": "unit-tests", "link": "https://github.com/o/r/actions/runs/123"}]
    md = CIMonitorService._build_feedback_md(target, "abc123", failed, "BUILD FAILED\nerror: boom")
    assert "https://github.com/o/r/pull/6" in md
    assert "abc123" in md
    assert "unit-tests" in md
    assert "BUILD FAILED" in md
    assert "Do NOT push" in md


def test_extract_failure_lines_noise_only_log_returns_empty():
    """A log whose every line is gh request-trace noise must extract to an
    empty string, not to the noise itself.  Regression: the round-2 feedback
    was pure '* Request ...' lines because the fallback tail kept them."""
    log = "\n".join(
        [
            "* Request at 2026-12-22 12:28:05.990352616 +0100 CET m=+0.013470884",
            "* Request to https://api.github.com/repos/o/r/actions/runs/1",
            "* Request took 351.300703ms",
            "* Response status: 200",
        ]
    )
    assert extract_failure_lines(log) == ""


def test_extract_failure_lines_fallback_still_drops_stack_noise():
    """Fallback tail (no failure-line match) must not be pure stack frames."""
    log = "\n".join(
        ["ordinary build line"] * 5
        + [f"\tat org.gradle.internal.X{i}.run(X{i}.kt:1)" for i in range(50)]
    )
    out = extract_failure_lines(log)
    assert "\tat org.gradle" not in out


def test_failed_logs_skips_run_without_logs_and_uses_next_same_name(monkeypatch):
    """Duplicated check names: the FIRST run's log is unavailable (empty
    stdout, trace-only stderr); the SECOND run carries the real failure.
    The feedback must contain the second run's extract - not noise, and not
    nothing.  Regression: name-dedup kept the first (empty) run and the
    feedback ended up as gh HTTP traces only."""
    import asyncio

    import server.services.ci_monitor_service as svc

    def fake_run(cmd, capture_output, text, timeout):
        rid = cmd[3]  # ["gh", "run", "view", <rid>, "--repo", ...]

        class R:
            if rid == "111":
                stdout = ""
                stderr = "* Request to https://api.github.com/x\n* Request took 1ms\n"
            else:
                stdout = (
                    "unit-tests\tstep\t2026-12-22T09:46:16Z "
                    "e: file:///home/runner/work/x/XTest.kt:45:9 "
                    "Unresolved reference 'runCurrent'.\n"
                )
                stderr = ""

        return R()

    monkeypatch.setattr(svc.subprocess, "run", fake_run)

    target = WatchTarget(
        task_id="pid:spec",
        project_id="pid",
        project_path=Path("/p"),
        spec_id="spec",
        pr_number=6,
        repo="o/r",
    )
    failed = [
        {"name": "unit-tests", "link": "https://github.com/o/r/actions/runs/111"},
        {"name": "unit-tests", "link": "https://github.com/o/r/actions/runs/222"},
    ]
    logs = asyncio.run(CIMonitorService._fetch_failed_logs(None, target, failed))
    assert "run 222" in logs
    assert "XTest.kt:45:9" in logs
    assert "* Request" not in logs
    assert "run 111" not in logs