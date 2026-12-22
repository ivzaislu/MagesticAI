"""Regression tests: worktree endpoints must accept full "projectId:specId" task ids.

During the live Windows E2E run (22.12.2026) the UI sent the full task id
format (``project_id:spec_id``, as used everywhere else in the API) to the
worktree endpoints. Only ``POST /{task_id}/worktree/merge`` parsed the
prefix; ``merge-preview``, ``resolve-uncommitted`` and ``resolve-git-merge``
looked up the spec directory under the raw id and failed with
``Task <id> not found`` even though the task existed.

The tests build a real (tiny) git project + worktree layout in tmp_path and
exercise the endpoints through a minimal FastAPI app, so no LLM or AI
service is ever reached: clean trees make every endpoint return its
"nothing to do" success path *after* the task lookup phase.
"""

import json
import subprocess
import sys
from pathlib import Path

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

# Insert apps/web-server (parent of server/) so `server` loads as a package
# (same pattern as test_cli_integration_endpoints.py).
sys.path.insert(0, str(Path(__file__).parent.parent / "apps" / "web-server"))

SPEC_ID = "001-add-clamp-function"
PROJECT_ID = "proj-1"

# (method, path suffix) for every worktree endpoint that receives task_id
# from the UI (api-adapter.ts passes the full task id).
ENDPOINTS = [
    ("GET", "/worktree/merge-preview"),
    ("POST", "/worktree/resolve-uncommitted"),
    ("POST", "/worktree/resolve-git-merge"),
]


def _git(cwd: Path, *args: str) -> None:
    subprocess.run(
        ["git", "-c", "user.email=test@test", "-c", "user.name=test", *args],
        cwd=cwd,
        check=True,
        capture_output=True,
    )


def _init_repo(path: Path) -> None:
    """Create a git repo with one commit and a clean working tree."""
    path.mkdir(parents=True, exist_ok=True)
    (path / "README.md").write_text("# project\n")
    _git(path, "init", "-q", "-b", "main")
    _git(path, "add", ".")
    _git(path, "commit", "-qm", "init")


@pytest.fixture
def client():
    """Minimal FastAPI app with only the tasks router (no server.main)."""
    from server.routes.tasks import router

    app = FastAPI()
    app.include_router(router, prefix="/api/tasks")
    return TestClient(app)


@pytest.fixture
def project_env(tmp_path, monkeypatch):
    """Project with a spec dir + worktree dir, and a data dir with projects.json.

    ``.openmagic-ai/`` is gitignored in the project repo so ``git status``
    stays clean and endpoints take their "nothing to do" success paths.
    """
    project = tmp_path / "project"
    spec_dir = project / ".openmagic-ai" / "specs" / SPEC_ID
    worktree = project / ".openmagic-ai" / "worktrees" / "tasks" / SPEC_ID

    _init_repo(project)
    (project / ".gitignore").write_text(".openmagic-ai/\n")
    _git(project, "add", ".gitignore")
    _git(project, "commit", "-qm", "ignore openmagic-ai dir")

    spec_dir.mkdir(parents=True, exist_ok=True)
    (spec_dir / "implementation_plan.json").write_text(
        json.dumps({"subtasks": [], "status": "completed"})
    )

    # The worktree is a separate repo in the test (in production it is a
    # `git worktree add` checkout); endpoints only need rev-parse to succeed.
    _init_repo(worktree)

    data_dir = tmp_path / "data"
    data_dir.mkdir()
    (data_dir / "projects.json").write_text(
        json.dumps({PROJECT_ID: {"path": str(project)}})
    )

    # routes/tasks.py imported these helpers by name — patch both namespaces.
    monkeypatch.setattr("server.routes.tasks.get_data_dir", lambda: data_dir)
    monkeypatch.setattr(
        "server.routes.tasks.get_data_file", lambda name: data_dir / name
    )

    return project


@pytest.mark.parametrize("method,suffix", ENDPOINTS)
def test_full_task_id_accepted(client, project_env, method, suffix):
    """Regression: 'projectId:specId' must resolve like a bare spec id."""
    task_id = f"{PROJECT_ID}:{SPEC_ID}"
    resp = client.request(method, f"/api/tasks/{task_id}{suffix}")
    assert resp.status_code == 200, resp.text
    data = resp.json()
    assert data.get("success") is True, data
    assert "not found" not in json.dumps(data).lower(), data


@pytest.mark.parametrize("method,suffix", ENDPOINTS)
def test_bare_spec_id_still_accepted(client, project_env, method, suffix):
    """Backward compatibility: the legacy bare spec id must keep working."""
    resp = client.request(method, f"/api/tasks/{SPEC_ID}{suffix}")
    assert resp.status_code == 200, resp.text
    data = resp.json()
    assert data.get("success") is True, data


@pytest.mark.parametrize("method,suffix", ENDPOINTS)
def test_unknown_task_still_reports_not_found(client, project_env, method, suffix):
    """A genuinely missing task must still fail with 'not found'."""
    resp = client.request(method, f"/api/tasks/{PROJECT_ID}:999-nope{suffix}")
    assert resp.status_code == 200, resp.text
    data = resp.json()
    assert data.get("success") is False
    assert "not found" in data.get("error", "").lower()
