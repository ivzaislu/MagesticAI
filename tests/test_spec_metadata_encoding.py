"""Regression tests: load_spec_metadata must not depend on the locale default encoding.

Real bug (Windows, 23.12.2026): ``GET /api/projects/{id}/tasks`` returned
HTTP 500 for a project whose task logs contained non-ASCII characters.
``load_spec_metadata`` read task_logs.json via ``Path.read_text()`` without
an explicit ``encoding``, so Python decoded the file with the locale default
(cp1251 on Windows). The file is written as UTF-8, decoding failed with
``UnicodeDecodeError: 'charmap' codec can't decode byte 0x98``, the exception
propagated out of the route and the whole task list crashed — the task
vanished from the UI even though it existed on disk.

Fix: explicit ``encoding="utf-8"`` on every read in the spec-metadata path
(plus ``UnicodeDecodeError`` tolerated next to ``JSONDecodeError``), so a
corrupted metadata file degrades gracefully instead of blanking the list.
"""

import json
import sys
from pathlib import Path

import pytest

# Insert apps/web-server (parent of server/) so `server` loads as a package
# (same pattern as test_worktree_task_id_parsing.py).
sys.path.insert(0, str(Path(__file__).parent.parent / "apps" / "web-server"))

from server.routes.tasks import load_spec_metadata  # noqa: E402

REQUIREMENTS = {
    "title": "Разработка API",
    "description": "Создать REST API для работы с задачами — с валидацией и → стрелками.",
}

TASK_LOGS = {
    "phases": {
        "discovery": {
            "status": "completed",
            "entries": [{"message": "Анализ завершён ✓"}],
        },
        "coding": {
            "status": "active",
            "entries": [{"message": "Пишем модуль — этап → 2 из 5"}],
        },
    }
}


@pytest.fixture()
def spec_dir(tmp_path: Path) -> Path:
    """A realistic spec directory with UTF-8 (non-ASCII) content everywhere."""
    d = tmp_path / "001-apimaker"
    d.mkdir()
    (d / "requirements.json").write_text(
        json.dumps(REQUIREMENTS, ensure_ascii=False), encoding="utf-8"
    )
    (d / "task_logs.json").write_text(
        json.dumps(TASK_LOGS, ensure_ascii=False), encoding="utf-8"
    )
    (d / "spec.md").write_text(
        "# Разработка API\n\nОписание задачи с русским текстом — тире и стрелка →\n",
        encoding="utf-8",
    )
    return d


def test_load_spec_metadata_reads_utf8_content(spec_dir: Path) -> None:
    """Metadata from UTF-8 files is decoded correctly (title, phase, status)."""
    metadata = load_spec_metadata(spec_dir)

    assert metadata["title"] == "Разработка API"
    assert "валидацией" in metadata["description"]
    # coding phase is active -> in_progress (discovery completed earlier)
    assert metadata["phase"] == "coding"
    assert metadata["status"] == "in_progress"


def test_load_spec_metadata_never_reads_without_explicit_encoding(
    spec_dir: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Guard: every Path.read_text() in the code path passes encoding explicitly.

    This is the actual regression guard: on Windows the default encoding is
    cp1251, and any read_text() without ``encoding`` reintroduces the 500.
    """
    real_read_text = Path.read_text

    def guarded_read_text(self: Path, encoding=None, errors=None, *args, **kwargs):
        if encoding is None:
            raise AssertionError(
                f"Path.read_text() called WITHOUT encoding on {self} — would use "
                "the locale default (cp1251 on Windows) and crash on UTF-8 content"
            )
        return real_read_text(self, encoding=encoding, errors=errors)

    monkeypatch.setattr(Path, "read_text", guarded_read_text)

    metadata = load_spec_metadata(spec_dir)
    assert metadata["title"] == "Разработка API"


def test_corrupted_logs_file_degrades_gracefully(spec_dir: Path) -> None:
    """A broken task_logs.json must not blank the whole task list."""
    (spec_dir / "task_logs.json").write_bytes(
        b'{"phases": {"coding": {"status": "active", "\xf9\xff"}}'  # invalid UTF-8
    )

    metadata = load_spec_metadata(spec_dir)

    # Title still comes from requirements.json; no exception raised.
    assert metadata["title"] == "Разработка API"
    assert metadata["status"] == "backlog"
