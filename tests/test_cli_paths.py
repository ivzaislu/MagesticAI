"""Tests for cross-platform CLI binary resolution (server/cli_paths.py).

The resolver must:
- prefer shutil.which (no shell, no login profile),
- keep the POSIX login-shell fallback (bash -l -c "which ..."),
- never require a login shell on Windows (npm .cmd shims instead),
- return None (graceful skip) when the CLI is not installed.
"""

import subprocess
import sys
import types
from pathlib import Path

import pytest

# Add web-server to path so we can import server modules
sys.path.insert(0, str(Path(__file__).parent.parent / "apps" / "web-server"))

from server import cli_paths


class _SpyRunner:
    """Records subprocess.run calls; returns a canned result."""

    def __init__(self, returncode: int = 1, stdout: str = "") -> None:
        self.calls: list[list[str]] = []
        self._returncode = returncode
        self._stdout = stdout

    def run(self, cmd, **kwargs):
        self.calls.append(list(cmd))
        return subprocess.CompletedProcess(
            args=cmd, returncode=self._returncode, stdout=self._stdout, stderr=""
        )


@pytest.fixture()
def spy_run(monkeypatch):
    spy = _SpyRunner()
    monkeypatch.setattr(cli_paths.subprocess, "run", spy.run)
    return spy


@pytest.fixture()
def no_which(monkeypatch):
    monkeypatch.setattr(cli_paths.shutil, "which", lambda name: None)


def _fake_sys(monkeypatch, platform: str) -> None:
    monkeypatch.setattr(
        cli_paths, "sys", types.SimpleNamespace(platform=platform)
    )


def test_which_hit_short_circuits(monkeypatch, spy_run):
    """A shutil.which hit is returned without spawning any shell."""
    monkeypatch.setattr(cli_paths.shutil, "which", lambda name: "/usr/bin/claude")
    _fake_sys(monkeypatch, "linux")

    assert cli_paths.resolve_cli_binary("claude") == "/usr/bin/claude"
    assert spy_run.calls == []


def test_which_hit_on_windows_never_uses_bash(monkeypatch, spy_run):
    monkeypatch.setattr(cli_paths.shutil, "which", lambda name: r"C:\npm\claude.cmd")
    _fake_sys(monkeypatch, "win32")

    assert cli_paths.resolve_cli_binary("claude") == r"C:\npm\claude.cmd"
    assert spy_run.calls == []


def test_posix_login_shell_fallback(monkeypatch, no_which, spy_run):
    """POSIX: bash -l -c 'which <name>' is used when PATH lookup fails."""
    _fake_sys(monkeypatch, "linux")
    spy = spy_run
    spy._returncode = 0
    spy._stdout = "/opt/login/bin/claude\n"

    assert cli_paths.resolve_cli_binary("claude") == "/opt/login/bin/claude"
    assert spy.calls == [["bash", "-l", "-c", "which claude"]]


def test_posix_candidates_after_failed_login_shell(monkeypatch, no_which, spy_run, tmp_path):
    """POSIX: well-known install locations are checked after the shell fallback."""
    _fake_sys(monkeypatch, "linux")
    # login shell finds nothing
    fake_home = tmp_path / "home"
    local_bin = fake_home / ".local" / "bin"
    local_bin.mkdir(parents=True)
    claude = local_bin / "claude"
    claude.write_text("")
    monkeypatch.setattr(Path, "home", classmethod(lambda cls: fake_home))

    result = cli_paths.resolve_cli_binary("claude")
    assert result == str(claude)
    # and the login shell WAS tried first (POSIX behaviour preserved)
    assert spy_run.calls and spy_run.calls[0][0] == "bash"


def test_windows_checks_npm_cmd_candidate_and_never_uses_bash(
    monkeypatch, no_which, spy_run, tmp_path
):
    """Windows: %APPDATA%\\npm\\<name>.cmd is found without any shell."""
    _fake_sys(monkeypatch, "win32")
    roaming = tmp_path / "roaming"
    npm_dir = roaming / "npm"
    npm_dir.mkdir(parents=True)
    shim = npm_dir / "claude.cmd"
    shim.write_text("@echo off\r\n")
    monkeypatch.setenv("APPDATA", str(roaming))
    monkeypatch.delenv("LOCALAPPDATA", raising=False)

    assert cli_paths.resolve_cli_binary("claude") == str(shim)
    assert spy_run.calls == []


def test_windows_missing_cli_returns_none(
    monkeypatch, no_which, spy_run, tmp_path
):
    _fake_sys(monkeypatch, "win32")
    roaming = tmp_path / "roaming"
    roaming.mkdir()
    monkeypatch.setenv("APPDATA", str(roaming))
    monkeypatch.delenv("LOCALAPPDATA", raising=False)

    assert cli_paths.resolve_cli_binary("claude") is None
    assert spy_run.calls == []


def test_bash_oserror_is_graceful(monkeypatch, no_which, tmp_path):
    """POSIX: a missing/failing bash must not raise — just keep going."""
    _fake_sys(monkeypatch, "linux")

    def _boom(cmd, **kwargs):
        raise OSError("no bash here")

    monkeypatch.setattr(cli_paths.subprocess, "run", _boom)
    monkeypatch.setattr(cli_paths, "posix_cli_candidates", lambda name: [])

    assert cli_paths.resolve_cli_binary("claude") is None


def test_extra_candidates_take_precedence(monkeypatch, no_which, spy_run, tmp_path):
    _fake_sys(monkeypatch, "win32")
    extra = tmp_path / "custom" / "claude.exe"
    extra.parent.mkdir()
    extra.write_text("")

    result = cli_paths.resolve_cli_binary("claude", extra_candidates=[extra.parent])
    # extra_candidates are Paths; a directory candidate must not match a file
    assert result is None

    result = cli_paths.resolve_cli_binary("claude", extra_candidates=[extra])
    assert result == str(extra)
