"""CI feedback loop for shipped tasks.

Watches GitHub Actions checks on PRs linked to finished tasks (via
``requirements.json`` metadata ``githubPrNumber``). When CI fails on the
latest head SHA, the task is returned to work automatically:

1. ``ci_feedback.md`` (failing checks + tail of failure logs) is written to
   the spec directory (and into the worktree spec dir so the agent sees it).
2. A pending ``ci-fix-N`` subtask is appended to the last plan phase.
3. The plan status flips to ``in_progress`` (reviewReason ``ci_failed``) and
   the agent build resumes with ``--force`` so it can fix the code.
4. After the fix run finishes, the worktree branch is pushed so CI runs on
   the new commit; the monitor then waits for the fresh results.

Loop guards: at most ``CI_MONITOR_MAX_FIX_ROUNDS`` auto-fix rounds per task,
never react twice to the same head SHA, never interfere while the task is
running or the PR is no longer open.

Env config:
  CI_MONITOR_ENABLED          default "true"
  CI_MONITOR_INTERVAL_SEC     default 60
  CI_MONITOR_MAX_FIX_ROUNDS   default 2
"""

from __future__ import annotations

import asyncio
import json
import logging
import os
import re
import subprocess
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

logger = logging.getLogger(__name__)

# Plan statuses that mean "task left the build loop" (backend -> frontend
# mapping in routes/tasks.py: review/completed/human_review all surface as
# human_review on the kanban). Tasks in these states with a linked PR are
# watched for CI results.
FINISHED_PLAN_STATUSES = {"review", "completed", "human_review"}

STATE_FILENAME = "ci_monitor_state.json"
FEEDBACK_FILENAME = "ci_feedback.md"

# Failure-log extract kept for the agent prompt / ci_feedback.md.
# Kept small on purpose: the feedback file lands in the agent's context on
# every fix round, and small local models hit HTTP 400 (context overflow)
# when it grows too large.
LOG_TAIL_LINES = 80
LOG_TAIL_CHARS = 5_000
# At most this many distinct failing checks get their log embedded.
LOG_MAX_CHUNKS = 2

# Lines worth keeping from a raw CI log.  A plain tail is useless for Gradle:
# the actual test failure ("Test > name FAILED" + assertion message) appears
# mid-log, followed by hundreds of lines of stack trace and framework noise
# that fills the tail.  So we select failure-relevant lines with a bit of
# following context instead.
_FAILURE_LINE_RE = re.compile(
    r"FAILED\b"
    r"|AssertionError|AssertionFailedError|ComparisonFailure|MultipleFailuresError"
    r"|expected:.*but was:"
    r"|What went wrong"
    # Kotlin/Gradle compiler errors: "e: file:///...X.kt:45:9 Unresolved
    # reference ...".  On GitHub Actions the line carries a
    # "unit-tests\t...\t<timestamp>Z " prefix, so anchor on whitespace
    # (or line start), not on "^".
    r"|(?:^|\s)e: "
    r"|error:"
    r"|Unresolved reference"
    r"|Caused by:"
    r"|Test.*failed|tests? failed",
    re.IGNORECASE,
)
# Pure framework/stack-trace noise that never helps the agent.
_NOISE_LINE_RE = re.compile(
    r"\bat (org|java|kotlin|android|androidx|com\.android|sun\.|jdk\.|groovy)\."
    r"|\.\.\. \d+ more"
    r"|^\* (Request|Response)"
)


def extract_failure_lines(output: str) -> str:
    """Pick failure-relevant lines out of a raw CI log.

    Keeps lines matching :data:`_FAILURE_LINE_RE` plus up to 3 following
    continuation lines (assertion messages usually span a few lines), drops
    stack-trace noise, and falls back to the plain tail when nothing matches.
    Capped by :data:`LOG_TAIL_LINES` and :data:`LOG_TAIL_CHARS`.
    """
    lines = output.splitlines()
    picked: list[str] = []
    i = 0
    n = len(lines)
    while i < n and len(picked) < LOG_TAIL_LINES:
        line = lines[i]
        if not _FAILURE_LINE_RE.search(line):
            i += 1
            continue
        if _NOISE_LINE_RE.search(line):
            i += 1
            continue
        # The failure line itself + a few continuation lines for the message
        chunk = [line]
        j = i + 1
        while j < n and len(chunk) < 4:
            nxt = lines[j]
            if _FAILURE_LINE_RE.search(nxt) or _NOISE_LINE_RE.search(nxt):
                break
            chunk.append(nxt)
            j += 1
        picked.append("\n".join(chunk))
        i = j

    if not picked:
        # Fallback tail: still drop known noise (stack frames, gh request
        # traces) so the feedback is never pure noise.  An empty result
        # tells the caller the log carries nothing usable.
        tail = [ln for ln in lines[-LOG_TAIL_LINES:] if not _NOISE_LINE_RE.search(ln)]
        text = "\n".join(tail)
    else:
        text = "\n".join(picked)
    if len(text) > LOG_TAIL_CHARS:
        text = text[:LOG_TAIL_CHARS] + "\n[...extract truncated...]"
    return text


# ---------------------------------------------------------------------------
# Pure helpers (unit-testable)
# ---------------------------------------------------------------------------


def _env_flag(name: str, default: bool) -> bool:
    raw = os.environ.get(name)
    if raw is None:
        return default
    return raw.strip().lower() in ("1", "true", "yes", "on")


def _env_int(name: str, default: int) -> int:
    raw = os.environ.get(name)
    if raw is None:
        return default
    try:
        value = int(raw)
        return value if value > 0 else default
    except ValueError:
        return default


def parse_pr_url(pr_url: str) -> tuple[str, int] | None:
    """Extract (owner/repo, pr_number) from a GitHub PR URL.

    Accepts https://github.com/owner/repo/pull/123 and git@github.com:owner/repo.
    Returns None when the URL does not match.
    """
    if not pr_url:
        return None
    match = re.search(r"github\.com[/:]([^/\s]+)/([^/\s]+?)(?:\.git)?/pull/(\d+)", pr_url)
    if not match:
        return None
    owner, repo, number = match.group(1), match.group(2), int(match.group(3))
    return f"{owner}/{repo}", number


def run_to_check(run: dict) -> dict:
    """Map a ``gh run list`` entry to the internal check shape.

    ``gh run list --json name,workflow,status,conclusion,databaseId,url``
    gives workflow runs; we normalize them to the same {name, bucket, link}
    dicts the rest of the service uses. ``status != completed`` means the
    run is queued/in progress; a completed run without a recognized
    success conclusion counts as failed.
    """
    status = str(run.get("status") or "").strip().lower()
    conclusion = str(run.get("conclusion") or "").strip().lower()
    if status != "completed":
        bucket = "pending"
    elif conclusion in ("success", "neutral"):
        bucket = "pass"
    elif conclusion == "skipped":
        bucket = "skipped"
    else:
        bucket = "fail"
    return {
        "name": str(run.get("name") or run.get("workflow") or "unknown"),
        "bucket": bucket,
        "link": str(run.get("url") or ""),
    }


def normalize_bucket(check: dict) -> str:
    """Normalize a check-run entry to pass/fail/pending/skipped.

    ``gh pr checks --json`` provides ``bucket`` directly; fall back to the
    ``state`` field (SUCCESS/FAILURE/PENDING/...) when bucket is absent.
    """
    bucket = str(check.get("bucket") or "").strip().lower()
    if bucket in ("pass", "fail", "pending", "skipped"):
        return bucket
    state = str(check.get("state") or "").strip().upper()
    if state in ("SUCCESS", "NEUTRAL", "SKIPPED"):
        return "pass" if state != "SKIPPED" else "skipped"
    if state in ("FAILURE", "TIMED_OUT", "CANCELLED", "STARTUP_FAILURE", "ACTION_REQUIRED"):
        return "fail"
    return "pending"


def failing_checks(checks: list[dict]) -> list[dict]:
    return [c for c in checks if normalize_bucket(c) == "fail"]


def pending_checks(checks: list[dict]) -> list[dict]:
    return [c for c in checks if normalize_bucket(c) == "pending"]


def should_react(checks: list[dict], state: dict, head_sha: str | None, max_rounds: int) -> bool:
    """Decide whether a CI failure on ``head_sha`` should trigger an auto-fix.

    Triggers only on a fresh failing SHA within the fix-round budget.
    """
    if not head_sha:
        return False
    if not checks:
        return False
    if not failing_checks(checks):
        return False
    if head_sha in (state.get("reacted_shas") or []):
        return False
    if int(state.get("fix_rounds") or 0) >= max_rounds:
        return False
    return True


def should_notify_green(checks: list[dict], state: dict, head_sha: str | None) -> bool:
    """Decide whether a fully green head SHA deserves a 'CI recovered' notice.

    Only after we have reacted to failures before, and not already announced
    for this SHA.
    """
    if not head_sha or not checks:
        return False
    if not (state.get("reacted_shas") or []):
        return False
    if head_sha == state.get("last_green_sha"):
        return False
    if failing_checks(checks) or pending_checks(checks):
        return False
    return True


def append_ci_subtask(plan: dict, round_num: int, failed_names: list[str]) -> dict:
    """Append a pending ci-fix subtask to the last phase (in place).

    Idempotent: a second call with the same round number is a no-op.
    The subtask is picked up by ``get_next_subtask()`` (status pending, no
    dependencies) so a resumed run.py session works on it immediately.
    """
    phases = plan.get("phases") or []
    if not phases:
        phases = [
            {
                "id": "ci-fix",
                "name": "CI fixes",
                "goal": "Fix CI failures reported by GitHub Actions",
                "subtasks": [],
            }
        ]
        plan["phases"] = phases

    phase = phases[-1]
    subtasks = phase.setdefault("subtasks", [])
    sub_id = f"ci-fix-{round_num}"

    # Supersede previously failed ci-fix subtasks (including one with the same
    # id as this round) before the idempotency check: a fresh round replaces
    # them so progress accounting reflects the current attempt only.
    subtasks[:] = [
        s
        for s in subtasks
        if not (
            str(s.get("id", "")).startswith("ci-fix-") and s.get("status") == "failed"
        )
    ]

    if any(s.get("id") == sub_id for s in subtasks):
        return plan

    names = ", ".join(failed_names[:3]) or "unknown checks"
    subtasks.append(
        {
            "id": sub_id,
            "title": f"Fix CI failure (round {round_num}): {names}",
            "description": (
                f"GitHub Actions CI is RED on the PR head commit. The failing "
                f"checks AND the failure logs are already in `{FEEDBACK_FILENAME}` "
                f"in the spec directory - read that file FIRST. Do NOT download "
                f"CI logs with curl/gh: everything you need is in it. Find the "
                f"failing assertion, locate the code it points at, and make the "
                f"minimal change so the assertion holds. If CI reports a "
                f"compiler 'Unresolved reference: X' error ON AN IMPORT LINE, "
                f"symbol X does not exist in that package/library version - do "
                f"NOT retry the same or a similar import; verify the API "
                f"exists in the dependency version actually in use (library "
                f"docs/source or existing usages in the repo) and adapt the "
                f"code instead. If the failure is a kotlinx-coroutines-test "
                f"'UncompletedCoroutinesError ... active child jobs', the test "
                f"left a long-lived coroutine running in the test scope: run "
                f"stateIn/collect coroutines in TestScope.backgroundScope (or "
                f"a dedicated Job the test cancels before finishing) and "
                f"cancel every collector you started. If an assertion fails on "
                f"its VALUE (not a compile error), re-derive the expectation "
                f"from the real semantics of the operators used (e.g. a "
                f"StateFlow's initial value IS visible to its first subscriber "
                f"until upstream emits) and correct the test - do not add "
                f"retries or extra waits to force it. If the project toolchain "
                f"(JDK/Gradle/etc.) is unavailable locally, do NOT try to run the "
                f"test suite - verify by static analysis instead. Commit in the "
                f"worktree. Do NOT push - the orchestrator pushes the branch "
                f"automatically after this session. Do not modify or revert "
                f"unrelated completed subtasks."
            ),
            "files": [],
            "acceptance": "The previously failing CI checks pass on the new commit.",
            "depends_on": [],
            "status": "pending",
        }
    )
    return plan


def default_state() -> dict:
    return {
        "fix_rounds": 0,
        "reacted_shas": [],
        "last_green_sha": None,
        "pending_push_after_run": False,
        "head_ref": None,
        "auto_fix_exhausted": False,
        "last_action": None,
        "last_push": None,
    }


def _now() -> str:
    return datetime.now(timezone.utc).isoformat()


# ---------------------------------------------------------------------------
# Service
# ---------------------------------------------------------------------------


@dataclass
class WatchTarget:
    task_id: str  # "{project_id}:{spec_id}"
    project_id: str
    project_path: Path
    spec_id: str
    pr_number: int
    repo: str  # "owner/repo"
    head_ref: str | None = None
    head_sha: str | None = None

    @property
    def spec_dir(self) -> Path:
        return self.project_path / ".openmagic-ai" / "specs" / self.spec_id

    @property
    def worktree_dir(self) -> Path:
        return self.project_path / ".openmagic-ai" / "worktrees" / "tasks" / self.spec_id


class CIMonitorService:
    """Background poller: GitHub Actions checks -> task reopen on failure."""

    def __init__(self) -> None:
        self.enabled = _env_flag("CI_MONITOR_ENABLED", True)
        self.interval_sec = _env_int("CI_MONITOR_INTERVAL_SEC", 60)
        self.max_fix_rounds = _env_int("CI_MONITOR_MAX_FIX_ROUNDS", 2)
        self._task: asyncio.Task | None = None
        self._stop_event: asyncio.Event | None = None

    # -- lifecycle ---------------------------------------------------------

    def start(self) -> None:
        if not self.enabled:
            logger.info("[CIMonitor] Disabled via CI_MONITOR_ENABLED")
            return
        if self._task is not None and not self._task.done():
            return
        self._stop_event = asyncio.Event()
        self._task = asyncio.create_task(self._loop(), name="ci-monitor")
        logger.info(
            "[CIMonitor] Started (interval=%ss, max_fix_rounds=%s)",
            self.interval_sec,
            self.max_fix_rounds,
        )

    async def stop(self) -> None:
        if self._stop_event is not None:
            self._stop_event.set()
        if self._task is not None:
            self._task.cancel()
            try:
                await self._task
            except (asyncio.CancelledError, Exception):  # pragma: no cover
                pass
            self._task = None
        logger.info("[CIMonitor] Stopped")

    async def _loop(self) -> None:
        assert self._stop_event is not None
        # Small initial delay so the server finishes booting first.
        try:
            await asyncio.wait_for(self._stop_event.wait(), timeout=15)
            return
        except asyncio.TimeoutError:
            pass
        while not self._stop_event.is_set():
            try:
                await self._cycle()
            except Exception:
                logger.exception("[CIMonitor] Cycle failed")
            try:
                await asyncio.wait_for(self._stop_event.wait(), timeout=self.interval_sec)
                return
            except asyncio.TimeoutError:
                continue

    # -- discovery ---------------------------------------------------------

    def _discover(self) -> list[WatchTarget]:
        from ..routes.projects import load_projects

        targets: list[WatchTarget] = []
        try:
            projects = load_projects()
        except (json.JSONDecodeError, OSError) as e:
            logger.warning("[CIMonitor] Cannot read projects.json: %s", e)
            return targets
        if not isinstance(projects, dict):
            return targets

        for project_id, project in projects.items():
            if not isinstance(project, dict) or not project.get("path"):
                continue
            project_path = Path(project["path"])
            specs_dir = project_path / ".openmagic-ai" / "specs"
            if not specs_dir.exists():
                continue
            for spec_dir in sorted(specs_dir.iterdir()):
                if not spec_dir.is_dir():
                    continue
                target = self._build_target(project_id, spec_dir)
                if target is not None:
                    targets.append(target)
        return targets

    def _build_target(self, project_id: str, spec_dir: Path) -> WatchTarget | None:
        req_file = spec_dir / "requirements.json"
        if not req_file.exists():
            return None
        try:
            reqs = json.loads(req_file.read_text(encoding="utf-8"))
        except (json.JSONDecodeError, OSError):
            return None
        metadata = reqs.get("metadata") or {}
        pr_number = metadata.get("githubPrNumber")
        if not pr_number:
            return None
        parsed = parse_pr_url(metadata.get("githubPrUrl") or "")
        if not parsed:
            logger.warning(
                "[CIMonitor] Task %s has githubPrNumber=%s but unparseable PR URL",
                spec_dir.name,
                pr_number,
            )
            return None
        repo, url_pr_number = parsed
        if url_pr_number != int(pr_number):
            logger.warning(
                "[CIMonitor] PR number mismatch for %s: metadata=%s url=%s",
                spec_dir.name,
                pr_number,
                url_pr_number,
            )

        # Only watch tasks that finished the build loop.
        plan_file = spec_dir / "implementation_plan.json"
        status = None
        if plan_file.exists():
            try:
                status = json.loads(plan_file.read_text(encoding="utf-8")).get("status")
            except (json.JSONDecodeError, OSError):
                status = None
        if status not in FINISHED_PLAN_STATUSES:
            return None

        spec_id = spec_dir.name
        return WatchTarget(
            task_id=f"{project_id}:{spec_id}",
            project_id=project_id,
            project_path=spec_dir.parent.parent.parent,
            spec_id=spec_id,
            pr_number=int(pr_number),
            repo=repo,
        )

    # -- state -------------------------------------------------------------

    @staticmethod
    def _load_state(spec_dir: Path) -> dict:
        state = default_state()
        state_file = spec_dir / STATE_FILENAME
        if state_file.exists():
            try:
                loaded = json.loads(state_file.read_text(encoding="utf-8"))
                if isinstance(loaded, dict):
                    state.update(loaded)
            except (json.JSONDecodeError, OSError) as e:
                logger.warning("[CIMonitor] Bad %s in %s: %s", STATE_FILENAME, spec_dir, e)
        return state

    @staticmethod
    def _save_state(spec_dir: Path, state: dict) -> None:
        state_file = spec_dir / STATE_FILENAME
        try:
            state_file.write_text(json.dumps(state, indent=2), encoding="utf-8")
        except OSError as e:
            logger.warning("[CIMonitor] Cannot write %s: %s", state_file, e)

    # -- GitHub access -----------------------------------------------------

    async def _gh_json(self, args: list[str]) -> Any | None:
        """Run a gh CLI command and parse JSON from stdout.

        Tolerates a non-zero exit code: some gh subcommands exit non-zero
        while still printing valid JSON (or print nothing at all when the
        query yields no rows), and neither should break the monitor loop.
        """

        def _run() -> subprocess.CompletedProcess:
            return subprocess.run(
                ["gh"] + args, capture_output=True, text=True, timeout=60
            )

        try:
            result = await asyncio.to_thread(_run)
        except FileNotFoundError:
            logger.error("[CIMonitor] gh CLI not installed")
            return None
        except subprocess.TimeoutExpired:
            logger.warning("[CIMonitor] gh command timed out: gh %s", " ".join(args))
            return None
        except Exception as e:
            logger.warning("[CIMonitor] gh command failed: %s", e)
            return None

        stdout = (result.stdout or "").strip()
        if not stdout:
            if result.returncode != 0:
                logger.warning(
                    "[CIMonitor] gh %s exited %s: %s",
                    " ".join(args),
                    result.returncode,
                    (result.stderr or "").strip()[:200],
                )
            return None
        try:
            return json.loads(stdout)
        except json.JSONDecodeError:
            logger.warning("[CIMonitor] gh %s returned non-JSON output", " ".join(args))
            return None

    async def _fetch_pr(self, target: WatchTarget) -> dict | None:
        data = await self._gh_json(
            [
                "pr",
                "view",
                str(target.pr_number),
                "--repo",
                target.repo,
                "--json",
                "state,headRefOid,headRefName",
            ]
        )
        if isinstance(data, dict):
            return data
        return None

    async def _fetch_checks(self, target: WatchTarget, head_sha: str) -> list[dict]:
        """List workflow runs for the PR head commit.

        NOTE: ``gh pr checks`` has no ``--json`` flag in current gh releases,
        so we go through ``gh run list --commit <sha>`` which does, and map
        the results with :func:`run_to_check`. The JSON field list is kept to
        fields supported across gh versions (``workflow`` is not available on
        older gh releases).
        """
        data = await self._gh_json(
            [
                "run",
                "list",
                "--repo",
                target.repo,
                "--commit",
                head_sha,
                "--limit",
                "30",
                "--json",
                "name,status,conclusion,databaseId,url",
            ]
        )
        if isinstance(data, list):
            return [run_to_check(r) for r in data if isinstance(r, dict)]
        return []

    async def _fetch_failed_logs(self, target: WatchTarget, failed: list[dict]) -> str:
        """Best-effort tail of ``gh run view --log-failed`` for failed checks.

        Deduplicates by check *name* as well as run id: some repos trigger the
        same workflow twice per push, and embedding both copies doubles the
        feedback file for no extra information.
        """
        chunks: list[str] = []
        seen_run_ids: set[str] = set()
        seen_names: set[str] = set()
        for check in failed:
            name = str(check.get("name") or "").strip().lower()
            if name and name in seen_names:
                continue
            link = str(check.get("link") or "")
            match = re.search(r"/actions/runs/(\d+)", link)
            if not match:
                continue
            run_id = match.group(1)
            if run_id in seen_run_ids:
                continue
            seen_run_ids.add(run_id)

            def _run(rid: str = run_id) -> subprocess.CompletedProcess:
                return subprocess.run(
                    ["gh", "run", "view", rid, "--repo", target.repo, "--log-failed"],
                    capture_output=True,
                    text=True,
                    timeout=90,
                )

            try:
                result = await asyncio.to_thread(_run)
            except Exception as e:
                logger.warning("[CIMonitor] Cannot fetch logs for run %s: %s", run_id, e)
                continue
            # stdout ONLY: gh writes HTTP-trace / download diagnostics to
            # stderr ("* Request ..." lines).  Concatenating stderr used to
            # fill the feedback with pure noise whenever a run's log was
            # unavailable (empty stdout + trace-only stderr).
            output = result.stdout or ""
            if not output.strip():
                logger.warning(
                    "[CIMonitor] No log output for run %s (expired or unavailable)",
                    run_id,
                )
                continue
            tail = extract_failure_lines(output)
            if not tail.strip():
                logger.warning("[CIMonitor] Log extract empty for run %s; skipping", run_id)
                continue
            # Mark the check name seen only once a useful chunk is in hand:
            # when the first run of a duplicated check has no usable log,
            # the next run with the same name still gets a chance - that is
            # where the real failure lines live.
            if name:
                seen_names.add(name)
            chunks.append(f"### Failure log: {check.get('name', 'unknown')} (run {run_id})\n{tail}")
            if len(chunks) >= LOG_MAX_CHUNKS:
                break
        return "\n\n".join(chunks)

    # -- reaction ----------------------------------------------------------

    async def _process_target(self, target: WatchTarget) -> None:
        from .agent_service import get_agent_service
        from ..websockets.events import broadcast_event, emit_task_error, emit_task_status

        agent_service = get_agent_service()
        state = self._load_state(target.spec_dir)

        # 1) Push the fix branch once the resumed run finished.
        if state.get("pending_push_after_run"):
            if agent_service.is_running(target.task_id):
                return  # agent still fixing; push when it finishes
            await self._push_worktree(target, state)
            return

        if agent_service.is_running(target.task_id):
            return

        pr = await self._fetch_pr(target)
        if not pr:
            return
        if str(pr.get("state", "")).upper() != "OPEN":
            return  # merged/closed: nothing to fix

        head_sha = pr.get("headRefOid")
        head_ref = pr.get("headRefName")
        if not head_sha:
            return
        if state.get("head_ref") != head_ref:
            state["head_ref"] = head_ref
            self._save_state(target.spec_dir, state)

        checks = await self._fetch_checks(target, head_sha)
        if not checks:
            return

        # 2) Fresh CI failure -> return the task to work.
        if should_react(checks, state, head_sha, self.max_fix_rounds):
            await self._react_to_failure(target, head_sha, head_ref, checks, state)
            return

        # Out of auto-fix budget: notify once, then leave the task alone.
        if failing_checks(checks) and not state.get("auto_fix_exhausted"):
            state["auto_fix_exhausted"] = True
            state["last_action"] = {"type": "auto_fix_exhausted", "head_sha": head_sha, "at": _now()}
            self._save_state(target.spec_dir, state)
            names = ", ".join(c.get("name", "?") for c in failing_checks(checks))
            await emit_task_error(
                target.task_id,
                f"CI still failing after {self.max_fix_rounds} auto-fix round(s): {names}. "
                f"Human attention needed (see ci_feedback.md).",
            )
            await broadcast_event(
                "task:ci_failed",
                {
                    "taskId": target.task_id,
                    "repo": target.repo,
                    "prNumber": target.pr_number,
                    "headSha": head_sha,
                    "failedChecks": [c.get("name") for c in failing_checks(checks)],
                    "autoFixExhausted": True,
                },
            )
            return

        # 3) Green again after previous failures -> notify.
        if should_notify_green(checks, state, head_sha):
            state["last_green_sha"] = head_sha
            state["auto_fix_exhausted"] = False
            state["last_action"] = {"type": "ci_green", "head_sha": head_sha, "at": _now()}
            self._save_state(target.spec_dir, state)
            await broadcast_event(
                "task:ci_green",
                {
                    "taskId": target.task_id,
                    "repo": target.repo,
                    "prNumber": target.pr_number,
                    "headSha": head_sha,
                },
            )
            logger.info("[CIMonitor] CI green for %s on %s", target.task_id, head_sha[:8])

    async def _react_to_failure(
        self,
        target: WatchTarget,
        head_sha: str,
        head_ref: str | None,
        checks: list[dict],
        state: dict,
    ) -> None:
        from .agent_service import get_agent_service
        from ..websockets.events import broadcast_event, emit_task_status

        failed = failing_checks(checks)
        failed_names = [str(c.get("name") or "unknown") for c in failed]
        round_num = int(state.get("fix_rounds") or 0) + 1
        logger.info(
            "[CIMonitor] CI failure on %s (%s) -> reopening task %s (round %s)",
            head_sha[:8],
            ", ".join(failed_names),
            target.task_id,
            round_num,
        )

        # a) ci_feedback.md in the main spec dir (user/frontend visibility)
        #    and in the worktree spec dir (what the agent actually sees).
        logs = await self._fetch_failed_logs(target, failed)
        feedback = self._build_feedback_md(target, head_sha, failed, logs)
        self._write_text_best_effort(target.spec_dir / FEEDBACK_FILENAME, feedback)
        worktree_spec = target.worktree_dir / ".openmagic-ai" / "specs" / target.spec_id
        if worktree_spec.exists():
            self._write_text_best_effort(worktree_spec / FEEDBACK_FILENAME, feedback)

        # b) Append the ci-fix subtask + flip the plan status.
        plan_file = target.spec_dir / "implementation_plan.json"
        try:
            plan = json.loads(plan_file.read_text(encoding="utf-8"))
        except (json.JSONDecodeError, OSError) as e:
            logger.error("[CIMonitor] Cannot read plan for %s: %s", target.task_id, e)
            return
        append_ci_subtask(plan, round_num, failed_names)
        plan["status"] = "in_progress"
        plan["reviewReason"] = "ci_failed"
        try:
            plan_file.write_text(json.dumps(plan, indent=2), encoding="utf-8")
        except OSError as e:
            logger.error("[CIMonitor] Cannot persist plan for %s: %s", target.task_id, e)
            return

        # c) Persist monitor state BEFORE resuming (crash-safe).
        state["fix_rounds"] = round_num
        reacted = list(state.get("reacted_shas") or [])
        if head_sha not in reacted:
            reacted.append(head_sha)
        state["reacted_shas"] = reacted[-10:]
        state["head_ref"] = head_ref or state.get("head_ref")
        state["pending_push_after_run"] = True
        state["last_action"] = {
            "type": "ci_fix_triggered",
            "round": round_num,
            "head_sha": head_sha,
            "failed_checks": failed_names,
            "at": _now(),
        }
        self._save_state(target.spec_dir, state)

        # d) Notify the UI.
        await emit_task_status(target.task_id, "in_progress", "ci_failed")
        await broadcast_event(
            "task:ci_failed",
            {
                "taskId": target.task_id,
                "repo": target.repo,
                "prNumber": target.pr_number,
                "headSha": head_sha,
                "failedChecks": failed_names,
                "round": round_num,
            },
        )

        # e) Resume the agent build with --force (plan changed -> hash changed).
        try:
            agent_service = get_agent_service()
            mode = "full"
            task_metadata_file = target.spec_dir / "task_metadata.json"
            if task_metadata_file.exists():
                try:
                    mode = json.loads(task_metadata_file.read_text(encoding="utf-8")).get("mode") or "full"
                except (json.JSONDecodeError, OSError):
                    pass
            await agent_service.start_task_execution(
                task_id=target.task_id,
                project_path=target.project_path,
                spec_id=target.spec_id,
                auto_continue=True,
                mode=mode,
                force=True,
            )
        except Exception as e:
            logger.exception("[CIMonitor] Failed to resume execution for %s", target.task_id)
            state["pending_push_after_run"] = False
            state["last_error"] = {"stage": "resume", "error": str(e), "at": _now()}
            self._save_state(target.spec_dir, state)
            # Put the task back where it was so it does not hang in in_progress.
            try:
                plan["status"] = "human_review"
                plan["reviewReason"] = "ci_failed_resume_error"
                plan_file.write_text(json.dumps(plan, indent=2), encoding="utf-8")
            except OSError:
                pass

    @staticmethod
    def _build_feedback_md(target: WatchTarget, head_sha: str, failed: list[dict], logs: str) -> str:
        lines = [
            "# CI feedback",
            "",
            f"- PR: https://github.com/{target.repo}/pull/{target.pr_number}",
            f"- Head commit: `{head_sha}`",
            f"- Detected at: {_now()}",
            f"- Failing checks: {', '.join(dict.fromkeys(str(c.get('name') or '?') for c in failed))}",
            "",
            "## What to do",
            "",
            "1. The failure logs are embedded below - do NOT fetch CI logs over",
            "   the network (curl/gh); everything you need is in this file.",
            "2. Find the failing test and its assertion message in the extract",
            "   below, locate the code it points at, and make the minimal change",
            "   so the assertion holds.",
            "3. If the project toolchain is unavailable locally, verify by",
            "   static analysis instead of running the test suite.",
            "4. Commit in the worktree. Do NOT push - the orchestrator pushes",
            "   the branch automatically after this session.",
            "5. Do NOT end the session without committing a fix - if you cannot",
            "   determine the cause, still commit your best minimal change and",
            "   explain it in the commit message.",
            "",
            "## Failure logs (failure-relevant extract)",
            "",
        ]
        if logs.strip():
            lines.append("```")
            lines.append(logs)
            lines.append("```")
        else:
            lines.append(
                "_Log fetch failed or was unavailable - open the check links on "
                "GitHub for details._"
            )
        return "\n".join(lines) + "\n"

    @staticmethod
    def _write_text_best_effort(path: Path, content: str) -> None:
        try:
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(content, encoding="utf-8")
        except OSError as e:
            logger.warning("[CIMonitor] Cannot write %s: %s", path, e)

    async def _push_worktree(self, target: WatchTarget, state: dict) -> None:
        from ..websockets.events import broadcast_event

        branch = state.get("head_ref") or target.head_ref
        worktree_dir = target.worktree_dir
        state["pending_push_after_run"] = False

        if not branch or not worktree_dir.exists():
            state["last_push"] = {
                "at": _now(),
                "skipped": f"branch={branch!r} worktree_exists={worktree_dir.exists()}",
            }
            self._save_state(target.spec_dir, state)
            return

        def _run() -> subprocess.CompletedProcess:
            return subprocess.run(
                ["git", "push", "origin", branch],
                cwd=str(worktree_dir),
                capture_output=True,
                text=True,
                timeout=120,
            )

        try:
            result = await asyncio.to_thread(_run)
        except subprocess.TimeoutExpired:
            logger.error("[CIMonitor] Push timed out for %s", target.task_id)
            state["last_push"] = {"at": _now(), "error": "timeout"}
            self._save_state(target.spec_dir, state)
            return
        except Exception as e:
            logger.error("[CIMonitor] Push failed for %s: %s", target.task_id, e)
            state["last_push"] = {"at": _now(), "error": str(e)}
            self._save_state(target.spec_dir, state)
            return

        output = ((result.stdout or "") + (result.stderr or "")).strip()
        state["last_push"] = {"at": _now(), "rc": result.returncode, "output": output[-500:]}
        self._save_state(target.spec_dir, state)

        if result.returncode != 0:
            logger.error("[CIMonitor] git push failed for %s: %s", target.task_id, output[:300])
            await broadcast_event(
                "task:error",
                {
                    "taskId": target.task_id,
                    "error": f"CI fix committed but branch push failed: {output[:200]}",
                },
            )
        elif "Everything up-to-date" in output:
            # The fix session produced no new commit; CI stays red on the same
            # SHA and the reacted-SHA guard prevents another auto round.
            logger.warning(
                "[CIMonitor] Fix run for %s produced no new commits; CI unchanged",
                target.task_id,
            )
            await broadcast_event(
                "task:error",
                {
                    "taskId": target.task_id,
                    "error": (
                        "The CI fix session ended without new commits; CI is still "
                        "failing on the previous commit. Human attention needed."
                    ),
                },
            )
        else:
            logger.info(
                "[CIMonitor] Pushed CI fix for %s (%s); waiting for fresh checks",
                target.task_id,
                branch,
            )

    # -- main cycle ----------------------------------------------------------

    async def _cycle(self) -> None:
        targets = self._discover()
        if not targets:
            return
        logger.debug("[CIMonitor] Watching %s task(s)", len(targets))
        for target in targets:
            try:
                await self._process_target(target)
            except Exception:
                logger.exception("[CIMonitor] Error processing %s", target.task_id)


# ---------------------------------------------------------------------------
# Singleton
# ---------------------------------------------------------------------------

_ci_monitor_service: CIMonitorService | None = None


def get_ci_monitor_service() -> CIMonitorService:
    global _ci_monitor_service
    if _ci_monitor_service is None:
        _ci_monitor_service = CIMonitorService()
    return _ci_monitor_service
