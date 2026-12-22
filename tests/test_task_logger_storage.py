"""Tests for task_logger storage robustness (Windows transient locks).

Regression: during live E2E on Windows (22.12.2026), ``os.replace`` inside
``LogStorage.save()`` failed 100% of the time for a window of ~90 seconds
with ``PermissionError [WinError 5]`` because antivirus/indexer software
briefly held a handle on the freshly written destination file. The save
loop now retries transient permission errors instead of dropping logs.
"""

import sys
from pathlib import Path
from unittest.mock import patch

import pytest

# Ensure backend package is importable
backend_path = Path(__file__).parent.parent / "apps" / "backend"
sys.path.insert(0, str(backend_path))

from task_logger.storage import LogStorage  # noqa: E402


@pytest.fixture
def storage(tmp_path):
    return LogStorage(tmp_path)


class TestReplaceWithRetry:
    """_replace_with_retry rides out transient ACCESS_DENIED windows."""

    def test_succeeds_first_attempt(self, storage, tmp_path):
        src = tmp_path / "src.json"
        dst = tmp_path / "dst.json"
        src.write_text("data")
        storage._replace_with_retry(src, dst)
        assert dst.read_text() == "data"
        assert not src.exists()

    def test_retries_on_permission_error(self, storage, tmp_path):
        src = tmp_path / "src.json"
        dst = tmp_path / "dst.json"
        src.write_text("data")

        calls = {"n": 0}
        import os as _os

        def flaky_replace(s, d):
            calls["n"] += 1
            if calls["n"] < 3:
                raise PermissionError(13, "Access is denied")
            return _os_replace_orig(s, d)

        _os_replace_orig = _os.replace

        with patch.object(_os, "replace", side_effect=flaky_replace), patch(
            "time.sleep"
        ) as mock_sleep:
            storage._replace_with_retry(src, dst)

        assert calls["n"] == 3
        assert dst.read_text() == "data"
        assert mock_sleep.call_count == 2

    def test_raises_after_exhausted_attempts(self, storage, tmp_path):
        src = tmp_path / "src.json"
        dst = tmp_path / "dst.json"
        src.write_text("data")

        with patch.object(
            sys.modules["os"], "replace", side_effect=PermissionError(13, "denied")
        ), patch("time.sleep"):
            with pytest.raises(PermissionError):
                storage._replace_with_retry(src, dst, attempts=3)

        assert src.exists()  # source kept for the caller to clean up
        assert not dst.exists()

    def test_save_surfaces_persistent_failure(self, storage, tmp_path, capsys):
        """save() swallows the error after retries (logs warning, keeps agent alive),
        but leaves no temp leftovers and no corrupt destination."""
        import os as _os

        with patch.object(_os, "replace", side_effect=PermissionError(13, "denied")), patch(
            "time.sleep"
        ):
            storage.save()  # must not propagate — agent loop keeps running

        captured = capsys.readouterr()
        assert "Failed to save task logs" in captured.err

        assert not storage.log_file.exists()
        leftovers = [p for p in tmp_path.glob(".task_logs_*")]
        assert leftovers == []
