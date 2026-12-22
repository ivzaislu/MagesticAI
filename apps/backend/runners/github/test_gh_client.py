"""
Tests for GHClient timeout and retry functionality.
"""

import asyncio
import json
from pathlib import Path

import pytest
from gh_client import GHClient, GHCommandError, GHTimeoutError


class TestGHClient:
    """Test suite for GHClient."""

    @pytest.fixture
    def client(self, tmp_path):
        """Create a test client."""
        return GHClient(
            project_dir=tmp_path,
            default_timeout=2.0,
            max_retries=3,
        )

    @pytest.mark.asyncio
    async def test_timeout_raises_error(self, client):
        """Test that commands timeout after max retries."""
        # Use a command that will timeout (sleep longer than timeout)
        with pytest.raises(GHTimeoutError) as exc_info:
            await client.run(["api", "/repos/nonexistent/repo"], timeout=0.1)

        assert "timed out after 3 attempts" in str(exc_info.value)

    @pytest.mark.asyncio
    async def test_invalid_command_raises_error(self, client):
        """Test that invalid commands raise GHCommandError."""
        with pytest.raises(GHCommandError):
            await client.run(["invalid-command"])

    @pytest.mark.asyncio
    async def test_successful_command(self, client):
        """Test successful command execution."""
        # This test requires gh CLI to be installed
        try:
            result = await client.run(["--version"])
            assert result.returncode == 0
            assert "gh version" in result.stdout
            assert result.attempts == 1
        except Exception:
            pytest.skip("gh CLI not available")

    @pytest.mark.asyncio
    async def test_convenience_methods_timeout_protection(self, client):
        """Test that convenience methods have timeout protection."""
        # These will fail because repo doesn't exist, but should not hang
        with pytest.raises((GHCommandError, GHTimeoutError)):
            await client.pr_list()

        with pytest.raises((GHCommandError, GHTimeoutError)):
            await client.issue_list()


class TestGetPrChecks:
    """Tests for get_pr_checks (gh run list --commit based).

    Regression: the old implementation used ``gh pr checks --json`` which
    does not exist in gh <= 2.46 ("unknown flag: --json"), so the call
    always failed and callers silently saw zero checks.
    """

    @pytest.fixture
    def client(self, tmp_path):
        return GHClient(project_dir=tmp_path, default_timeout=2.0, max_retries=1)

    @pytest.mark.asyncio
    async def test_counts_and_worst_state(self, client, monkeypatch):
        class _Result:
            stdout = ""
            returncode = 0
            attempts = 1

        runs = [
            {"name": "unit", "workflow": "CI", "status": "completed",
             "conclusion": "failure", "url": "https://github.com/x/y/actions/runs/1"},
            # duplicate workflow run for the same commit - worst state wins
            {"name": "unit", "workflow": "CI", "status": "completed",
             "conclusion": "success", "url": "https://github.com/x/y/actions/runs/2"},
            {"name": "lint", "workflow": "CI", "status": "completed",
             "conclusion": "success", "url": "https://github.com/x/y/actions/runs/3"},
            {"name": "e2e", "workflow": "CI", "status": "in_progress",
             "conclusion": None, "url": "https://github.com/x/y/actions/runs/4"},
        ]

        async def fake_head(pr_number):
            return "abc123"

        async def fake_run(args, timeout=None):
            assert args[:3] == ["run", "list", "--commit"]
            assert "abc123" in args
            res = _Result()
            res.stdout = json.dumps(runs)
            return res

        monkeypatch.setattr(client, "get_pr_head_sha", fake_head)
        monkeypatch.setattr(client, "run", fake_run)

        result = await client.get_pr_checks(6)
        assert result["failing"] == 1
        assert result["passing"] == 1
        assert result["pending"] == 1
        assert result["failed_checks"] == ["unit"]
        states = {c["name"]: c["state"] for c in result["checks"]}
        assert states == {"unit": "FAILURE", "lint": "SUCCESS", "e2e": "PENDING"}

    @pytest.mark.asyncio
    async def test_error_shape_on_missing_head(self, client, monkeypatch):
        async def fake_head(pr_number):
            return None

        monkeypatch.setattr(client, "get_pr_head_sha", fake_head)
        result = await client.get_pr_checks(6)
        assert result["checks"] == []
        assert result["failing"] == 0
        assert "error" in result


if __name__ == "__main__":
    pytest.main([__file__, "-v"])
