#!/usr/bin/env python3
"""
Platform-aware install/detect endpoints (git.py, github.py, cli_accounts.py)
============================================================================

Regression tests for P1-B: bash-only install/detect endpoints broke on
Windows (`bash -l -c`, curl|bash, fnm, apt-get).

Contract under test:
- On win32 bash is NEVER spawned; detection uses shutil.which + Windows
  candidates (%APPDATA%\\npm, Program Files); installs use native
  npm.cmd / winget, or return an honest "not supported on Windows" error.
- On POSIX the old behavior is preserved (bash -l -c "which <bin>"
  fallback, bash-based installers).

Strategy: unit tests with mocked subprocess.run and shutil.which.
sys.platform is monkeypatched, so the suite is platform-independent
(runs on both Windows dev machines and Linux CI).
"""

import asyncio
import subprocess
import sys
from pathlib import Path

import pytest

# Load route modules from apps/web-server (same pattern as
# test_cli_integration_endpoints.py).
_WEB_SERVER = Path(__file__).resolve().parent.parent / "apps" / "web-server"
if str(_WEB_SERVER) not in sys.path:
    sys.path.insert(0, str(_WEB_SERVER))

from server.routes import cli_accounts as cli_accounts_routes  # noqa: E402
from server.routes import git as git_routes  # noqa: E402
from server.routes import github as github_routes  # noqa: E402

# =============================================================================
# Helpers
# =============================================================================

def cp(args, returncode=0, stdout="", stderr=""):
    return subprocess.CompletedProcess(args, returncode, stdout=stdout, stderr=stderr)


class SubprocessRecorder:
    """Records subprocess.run calls; optionally forbids bash.

    When forbid_bash is set, any call whose program is `bash` (or contains
    it, e.g. `bash -l -c ...`) raises AssertionError immediately — this is
    the core "bash NEVER runs on Windows" assertion.
    """

    def __init__(self, responder=None, forbid_bash=True):
        self.calls: list[list] = []
        self._responder = responder or (lambda args, **kw: cp(args))
        self._forbid_bash = forbid_bash

    def __call__(self, args, **kwargs):
        args = list(args)
        self.calls.append(args)
        if self._forbid_bash and args and "bash" in str(args[0]):
            raise AssertionError(f"bash must never be invoked: {args}")
        return self._responder(args, **kwargs)

    def bash_calls(self):
        return [c for c in self.calls if c and "bash" in str(c[0])]


@pytest.fixture
def win32(monkeypatch):
    monkeypatch.setattr(sys, "platform", "win32")


@pytest.fixture
def posix(monkeypatch):
    monkeypatch.setattr(sys, "platform", "linux")


@pytest.fixture
def fake_which(monkeypatch):
    """Install a fake shutil.which backed by a dict of name -> path/None."""
    table: dict[str, str | None] = {}

    def _which(name, *args, **kwargs):
        return table.get(name)

    monkeypatch.setattr(git_routes.shutil, "which", _which)
    monkeypatch.setattr(github_routes.shutil, "which", _which)
    monkeypatch.setattr(cli_accounts_routes.shutil, "which", _which)
    return table


@pytest.fixture
def mock_subprocess(monkeypatch):
    """Install a SubprocessRecorder as subprocess.run everywhere."""
    holder: dict = {}

    def install(responder=None, forbid_bash=True) -> SubprocessRecorder:
        rec = SubprocessRecorder(responder=responder, forbid_bash=forbid_bash)
        monkeypatch.setattr(git_routes.subprocess, "run", rec)
        monkeypatch.setattr(github_routes.subprocess, "run", rec)
        monkeypatch.setattr(cli_accounts_routes.subprocess, "run", rec)
        holder["rec"] = rec
        return rec

    return install


def set_appdata(monkeypatch, tmp_path):
    monkeypatch.setenv("APPDATA", str(tmp_path))


def set_program_files(monkeypatch, tmp_path):
    monkeypatch.setenv("ProgramFiles", str(tmp_path / "ProgramFiles"))


# =============================================================================
# git.py — GET /claude-code/version (detect)
# =============================================================================

class TestClaudeVersionDetect:
    def test_win32_not_installed_no_bash(self, win32, fake_which, mock_subprocess, tmp_path, monkeypatch):
        set_appdata(monkeypatch, tmp_path)
        rec = mock_subprocess()
        # claude not on PATH, no %APPDATA%\npm candidate, no node
        resp = asyncio.run(git_routes.check_claude_code_version())
        assert rec.bash_calls() == []
        assert rec.calls == []
        assert resp["installed"] is None
        assert resp["nodeAvailable"] is False

    def test_win32_uses_appdata_candidate(self, win32, fake_which, mock_subprocess, tmp_path, monkeypatch):
        set_appdata(monkeypatch, tmp_path)
        claude_cmd = tmp_path / "npm" / "claude.cmd"
        claude_cmd.parent.mkdir(parents=True, exist_ok=True)
        claude_cmd.write_text("@echo off\r\n")

        def responder(args, **kw):
            if args and args[-1] == "--version":
                return cp(args, 0, stdout="2.1.5 (Claude Code)")
            return cp(args)

        rec = mock_subprocess(responder=responder)

        resp = asyncio.run(git_routes.check_claude_code_version())
        assert rec.bash_calls() == []
        # version probe went through the .cmd shim, not bash
        assert any(c[0] == str(claude_cmd) for c in rec.calls)
        assert resp["installed"] == "2.1.5 (Claude Code)"

    def test_win32_which_wins_over_candidates(self, win32, fake_which, mock_subprocess, tmp_path, monkeypatch):
        set_appdata(monkeypatch, tmp_path)
        fake_which["claude"] = r"C:\some\where\claude.exe"

        def responder(args, **kw):
            if args and args[-1] == "--version":
                return cp(args, 0, stdout="9.9.9")
            return cp(args)

        rec = mock_subprocess(responder=responder)
        resp = asyncio.run(git_routes.check_claude_code_version())
        assert rec.calls[0][0] == r"C:\some\where\claude.exe"
        assert resp["installed"] == "9.9.9"

    def test_posix_keeps_bash_fallback(self, posix, fake_which, mock_subprocess):
        fake_which["claude"] = None
        fake_which["node"] = "/usr/bin/node"

        def responder(args, **kw):
            if args and args[0] == "bash":
                assert "-l" in args and "which claude" in args[-1]
                return cp(args, 0, stdout="/home/u/.local/bin/claude")
            if args and args[-1] == "--version":
                return cp(args, 0, stdout="1.2.3")
            return cp(args)

        rec = mock_subprocess(responder=responder, forbid_bash=False)
        resp = asyncio.run(git_routes.check_claude_code_version())
        assert len(rec.bash_calls()) == 1
        assert resp["installed"] == "1.2.3"

    def test_posix_which_hit_skips_bash(self, posix, fake_which, mock_subprocess):
        fake_which["claude"] = "/usr/local/bin/claude"

        def responder(args, **kw):
            if args and args[-1] == "--version":
                return cp(args, 0, stdout="4.5.6")
            return cp(args)

        rec = mock_subprocess(responder=responder, forbid_bash=False)
        resp = asyncio.run(git_routes.check_claude_code_version())
        assert rec.bash_calls() == []
        assert resp["installed"] == "4.5.6"


# =============================================================================
# git.py — POST /claude-code/install
# =============================================================================

class TestClaudeInstall:
    def test_win32_already_installed_no_bash(self, win32, fake_which, mock_subprocess):
        fake_which["claude"] = r"C:\npm\claude.cmd"

        def responder(args, **kw):
            if args and args[-1] == "--version":
                return cp(args, 0, stdout="2.0.0")
            return cp(args)

        rec = mock_subprocess(responder=responder)
        resp = asyncio.run(git_routes.install_claude_code())
        assert rec.bash_calls() == []
        assert resp["success"] is True
        assert "already-installed" in resp["data"]["steps_completed"]

    def test_win32_no_node_returns_honest_error(self, win32, fake_which, mock_subprocess, tmp_path, monkeypatch):
        set_appdata(monkeypatch, tmp_path)
        # claude/npm/node all missing
        rec = mock_subprocess()
        resp = asyncio.run(git_routes.install_claude_code())
        assert rec.bash_calls() == []
        assert rec.calls == []  # nothing executed at all
        assert resp["success"] is False
        assert "not supported on Windows" in resp["error"]
        assert "Node.js" in resp["error"]

    def test_win32_installs_via_npm_cmd(self, win32, fake_which, mock_subprocess, tmp_path, monkeypatch):
        set_appdata(monkeypatch, tmp_path)
        fake_which["npm"] = r"C:\node\npm.cmd"
        fake_which["node"] = r"C:\node\node.exe"
        # claude missing everywhere initially

        def responder(args, **kw):
            if args and "install" in args and "@anthropic-ai/claude-code" in args:
                # simulate npm creating the global shim
                shim = tmp_path / "npm" / "claude.cmd"
                shim.parent.mkdir(parents=True, exist_ok=True)
                shim.write_text("@echo off\r\n")
                return cp(args, 0)
            if args and args[-1] == "--version":
                return cp(args, 0, stdout="3.0.0")
            return cp(args)

        rec = mock_subprocess(responder=responder)
        resp = asyncio.run(git_routes.install_claude_code())
        assert rec.bash_calls() == []
        assert resp["success"] is True
        assert resp["data"]["version"] == "3.0.0"
        assert resp["data"]["steps_completed"] == ["node-present", "claude-code"]
        install_calls = [c for c in rec.calls if "install" in c]
        assert install_calls == [[r"C:\node\npm.cmd", "install", "-g", "@anthropic-ai/claude-code"]]

    def test_win32_npm_install_failure(self, win32, fake_which, mock_subprocess, tmp_path, monkeypatch):
        set_appdata(monkeypatch, tmp_path)
        fake_which["npm"] = r"C:\node\npm.cmd"
        fake_which["node"] = r"C:\node\node.exe"

        def responder(args, **kw):
            if "install" in args:
                return cp(args, 1, stderr="npm ERR! boom")
            return cp(args)

        rec = mock_subprocess(responder=responder)
        resp = asyncio.run(git_routes.install_claude_code())
        assert rec.bash_calls() == []
        assert resp["success"] is False
        assert "npm ERR! boom" in resp["error"]

    def test_posix_install_keeps_bash_flow(self, posix, fake_which, mock_subprocess):
        # claude already installed, discovered via bash login shell
        fake_which["claude"] = None

        def responder(args, **kw):
            if args and args[0] == "bash":
                if "which claude" in args[-1]:
                    return cp(args, 0, stdout="/usr/local/bin/claude")
                if "--version" in args[-1]:
                    return cp(args, 0, stdout="claude 7.7.7")
                return cp(args, 0)
            if args and args[-1] == "--version":
                return cp(args, 0, stdout="7.7.7")
            return cp(args)

        rec = mock_subprocess(responder=responder, forbid_bash=False)
        resp = asyncio.run(git_routes.install_claude_code())
        assert rec.bash_calls()  # bash WAS used on POSIX
        assert resp["success"] is True
        assert "already-installed" in resp["data"]["steps_completed"]


# =============================================================================
# github.py — POST /github/cli/install
# =============================================================================

class TestGitHubCliInstall:
    def test_win32_already_installed_no_bash(self, win32, fake_which, mock_subprocess):
        fake_which["gh"] = r"C:\Program Files\GitHub CLI\gh.exe"

        def responder(args, **kw):
            if args and args[-1] == "--version":
                return cp(args, 0, stdout="gh version 2.60.0")
            return cp(args)

        rec = mock_subprocess(responder=responder)
        resp = github_routes.install_github_cli()
        assert rec.bash_calls() == []
        assert resp["success"] is True
        assert "already-installed" in resp["data"]["steps_completed"]

    def test_win32_installs_via_winget(self, win32, fake_which, mock_subprocess, tmp_path, monkeypatch):
        set_program_files(monkeypatch, tmp_path)
        fake_which["winget"] = r"C:\Windows\System32\winget.exe"
        # gh missing before install
        gh_dir = tmp_path / "ProgramFiles" / "GitHub CLI"

        def responder(args, **kw):
            if args and "GitHub.cli" in args:  # winget install call
                gh_dir.mkdir(parents=True, exist_ok=True)
                (gh_dir / "gh.exe").write_text("fake")
                return cp(args, 0)
            if args and args[-1] == "--version":
                return cp(args, 0, stdout="gh version 2.62.1")
            return cp(args)

        rec = mock_subprocess(responder=responder)
        resp = github_routes.install_github_cli()
        assert rec.bash_calls() == []
        assert resp["success"] is True
        assert resp["data"]["version"] == "gh version 2.62.1"
        assert resp["data"]["steps_completed"] == ["gh-installed"]
        winget_calls = [c for c in rec.calls if "GitHub.cli" in c]
        assert len(winget_calls) == 1
        assert "--id" in winget_calls[0] and "GitHub.cli" in winget_calls[0]

    def test_win32_no_winget_returns_honest_error(self, win32, fake_which, mock_subprocess, tmp_path, monkeypatch):
        set_program_files(monkeypatch, tmp_path)  # no GitHub CLI installed there either
        rec = mock_subprocess()
        resp = github_routes.install_github_cli()
        assert rec.bash_calls() == []
        assert rec.calls == []
        assert resp["success"] is False
        assert "not supported on Windows" in resp["error"]
        assert "cli.github.com" in resp["error"]

    def test_posix_install_keeps_apt_flow(self, posix, fake_which, mock_subprocess):
        state = {"gh_checked": 0}

        def responder(args, **kw):
            assert args and args[0] == "bash", f"POSIX flow must go through bash: {args}"
            cmd = args[-1]
            if "apt-get" in cmd:
                return cp(args, 0)
            if cmd.strip() == "gh --version":
                state["gh_checked"] += 1
                if state["gh_checked"] == 1:
                    return cp(args, 1, stderr="gh: not found")
                return cp(args, 0, stdout="gh version 2.61.0")
            return cp(args, 1)

        rec = mock_subprocess(responder=responder, forbid_bash=False)
        resp = github_routes.install_github_cli()
        assert rec.bash_calls()
        assert any("apt-get" in c[-1] for c in rec.bash_calls())
        assert resp["success"] is True
        assert resp["data"]["version"] == "gh version 2.61.0"
        assert resp["data"]["steps_completed"] == ["gh-installed"]

    def test_posix_already_installed(self, posix, fake_which, mock_subprocess):
        def responder(args, **kw):
            if args and args[0] == "bash":
                return cp(args, 0, stdout="gh version 2.59.0")
            return cp(args)

        rec = mock_subprocess(responder=responder, forbid_bash=False)
        resp = github_routes.install_github_cli()
        assert rec.bash_calls()
        assert resp["success"] is True
        assert resp["data"]["version"] == "gh version 2.59.0"


# =============================================================================
# cli_accounts.py — detect (_detect_cli_version)
# =============================================================================

class TestCLIDetect:
    def test_win32_uses_appdata_candidate(self, win32, fake_which, mock_subprocess, tmp_path, monkeypatch):
        set_appdata(monkeypatch, tmp_path)
        shim = tmp_path / "npm" / "codex.cmd"
        shim.parent.mkdir(parents=True, exist_ok=True)
        shim.write_text("@echo off\r\n")

        def responder(args, **kw):
            if args and args[-1] == "--version":
                return cp(args, 0, stdout="codex-cli 0.5.2")
            return cp(args)

        rec = mock_subprocess(responder=responder)
        version = cli_accounts_routes._detect_cli_version("codex")
        assert rec.bash_calls() == []
        # version probe uses the resolved .cmd shim path
        assert rec.calls and rec.calls[0][0] == str(shim)
        assert version == "0.5.2"

    def test_win32_missing_binary_returns_none(self, win32, fake_which, mock_subprocess, tmp_path, monkeypatch):
        set_appdata(monkeypatch, tmp_path)
        rec = mock_subprocess()
        version = cli_accounts_routes._detect_cli_version("codex")
        assert rec.bash_calls() == []
        assert rec.calls == []
        assert version is None

    def test_posix_keeps_bash_fallback(self, posix, fake_which, mock_subprocess):
        fake_which["gemini"] = None

        def responder(args, **kw):
            if args and args[0] == "bash":
                assert "which gemini" in args[-1]
                return cp(args, 0, stdout="/usr/local/bin/gemini")
            if args and args[-1] == "--version":
                return cp(args, 0, stdout="gemini 1.2.3")
            return cp(args)

        rec = mock_subprocess(responder=responder, forbid_bash=False)
        version = cli_accounts_routes._detect_cli_version("gemini")
        assert rec.bash_calls()
        assert version == "1.2.3"

    def test_posix_which_hit_skips_bash(self, posix, fake_which, mock_subprocess):
        fake_which["codex"] = "/usr/local/bin/codex"

        def responder(args, **kw):
            if args and args[-1] == "--version":
                return cp(args, 0, stdout="codex-cli 0.1.0")
            return cp(args)

        rec = mock_subprocess(responder=responder, forbid_bash=False)
        version = cli_accounts_routes._detect_cli_version("codex")
        assert rec.bash_calls() == []
        assert version == "0.1.0"


# =============================================================================
# cli_accounts.py — POST /cli-accounts/{cli}/install
# =============================================================================

class TestCLIInstall:
    def test_win32_installs_via_npm_cmd(self, win32, fake_which, mock_subprocess, tmp_path, monkeypatch):
        set_appdata(monkeypatch, tmp_path)
        fake_which["node"] = r"C:\node\node.exe"
        fake_which["npm"] = r"C:\node\npm.cmd"
        # codex not detected before/after except via npm shim created below

        def responder(args, **kw):
            if args and "install" in args:
                shim = tmp_path / "npm" / "codex.cmd"
                shim.parent.mkdir(parents=True, exist_ok=True)
                shim.write_text("@echo off\r\n")
                return cp(args, 0)
            if args and args[-1] == "--version":
                return cp(args, 0, stdout="codex-cli 0.4.0")
            return cp(args)

        rec = mock_subprocess(responder=responder)
        resp = cli_accounts_routes.install_or_update_cli("codex")
        assert rec.bash_calls() == []
        assert resp["success"] is True
        assert resp["wasUpdate"] is False
        assert resp["version"] == "0.4.0"
        assert [r"C:\node\npm.cmd", "install", "-g", "@openai/codex"] in rec.calls

    def test_win32_no_node_returns_honest_error(self, win32, fake_which, mock_subprocess, tmp_path, monkeypatch):
        set_appdata(monkeypatch, tmp_path)
        rec = mock_subprocess()
        resp = cli_accounts_routes.install_or_update_cli("gemini")
        assert rec.bash_calls() == []
        assert rec.calls == []
        assert resp["success"] is False
        assert "not supported on Windows" in resp["error"]

    def test_win32_reports_update_when_already_installed(
        self, win32, fake_which, mock_subprocess, tmp_path, monkeypatch
    ):
        set_appdata(monkeypatch, tmp_path)
        fake_which["node"] = r"C:\node\node.exe"
        fake_which["npm"] = r"C:\node\npm.cmd"
        # pre-installed codex discovered via APPDATA candidate
        shim = tmp_path / "npm" / "codex.cmd"
        shim.parent.mkdir(parents=True, exist_ok=True)
        shim.write_text("@echo off\r\n")

        def responder(args, **kw):
            if args and args[-1] == "--version":
                return cp(args, 0, stdout="codex-cli 0.3.1")
            return cp(args)

        rec = mock_subprocess(responder=responder)
        resp = cli_accounts_routes.install_or_update_cli("codex")
        assert rec.bash_calls() == []
        assert resp["success"] is True
        assert resp["wasUpdate"] is True

    def test_posix_install_keeps_bash_detect(self, posix, fake_which, mock_subprocess):
        fake_which["codex"] = None
        fake_which["node"] = "/usr/bin/node"
        fake_which["npm"] = "/usr/bin/npm"

        def responder(args, **kw):
            if args and args[-1] == "--version":
                return cp(args, 0, stdout="codex-cli 0.8.0")
            if args and args[0] == "bash":
                if "which codex" in args[-1]:
                    return cp(args, 0, stdout="/usr/local/bin/codex")
                return cp(args, 0)
            return cp(args)

        rec = mock_subprocess(responder=responder, forbid_bash=False)
        resp = cli_accounts_routes.install_or_update_cli("codex")
        assert rec.bash_calls()  # bash WAS used on POSIX for detection
        assert resp["success"] is True
