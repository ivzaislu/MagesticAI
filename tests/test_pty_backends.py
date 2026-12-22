#!/usr/bin/env python3
"""
Tests for platform-aware PTY backends and shell detection.

Covers the in-app terminal stack (WebSocket + xterm.js) on Windows:

- ``get_default_shell()`` — Windows pwsh/powershell/cmd chain, POSIX
  $SHELL → /bin/sh → /bin/bash chain (mocked, runs on any OS);
- ``create_backend()`` — platform-based backend selection;
- ``WinPtyBackend`` against a mocked ``winpty`` module (pywinpty 3.x
  API: PTY(cols, rows), spawn(appname, cmdline, cwd, env),
  read(blocking=False), set_size, get_exitstatus, cancel_io teardown);
- ``PTYSession`` lifecycle against a mocked backend (public API
  contract used by the WebSocket terminal route);
- live ConPTY smoke test (skipped off Windows / without pywinpty).
"""

import signal
import sys
import time
from pathlib import Path
from unittest.mock import MagicMock, patch
from uuid import uuid4

import pytest

# Add web-server to path so server modules are importable
sys.path.insert(0, str(Path(__file__).parent.parent / "apps" / "web-server"))

from server.pty import backends
from server.pty.backends import (
    PosixPtyBackend,
    PtyBackend,
    WinPtyBackend,
    create_backend,
)
from server.pty.session import PTYSession
from server.pty.shells import get_default_shell


# ---------------------------------------------------------------------------
# Shell detection
# ---------------------------------------------------------------------------


class TestGetDefaultShell:
    """get_default_shell() must be platform-aware, not hardcoded /bin/bash."""

    def test_windows_prefers_pwsh(self, monkeypatch):
        monkeypatch.setattr(sys, "platform", "win32")
        paths = {
            "pwsh.exe": r"C:\pwsh\pwsh.exe",
            "powershell.exe": r"C:\Windows\System32\WindowsPowerShell\v1.0\powershell.exe",
            "cmd.exe": r"C:\Windows\System32\cmd.exe",
        }
        monkeypatch.setattr("server.pty.shells.shutil.which", paths.get)
        assert get_default_shell() == r"C:\pwsh\pwsh.exe"

    def test_windows_falls_back_to_powershell(self, monkeypatch):
        monkeypatch.setattr(sys, "platform", "win32")

        def fake_which(name):
            if name == "pwsh.exe":
                return None
            if name == "powershell.exe":
                return r"C:\Windows\System32\WindowsPowerShell\v1.0\powershell.exe"
            return r"C:\Windows\System32\cmd.exe"

        monkeypatch.setattr("server.pty.shells.shutil.which", fake_which)
        assert get_default_shell().endswith("powershell.exe")

    def test_windows_falls_back_to_cmd(self, monkeypatch):
        monkeypatch.setattr(sys, "platform", "win32")
        monkeypatch.setattr(
            "server.pty.shells.shutil.which",
            lambda name: r"C:\Windows\System32\cmd.exe" if name == "cmd.exe" else None,
        )
        assert get_default_shell() == r"C:\Windows\System32\cmd.exe"

    def test_windows_without_any_shell_returns_cmd_name(self, monkeypatch):
        monkeypatch.setattr(sys, "platform", "win32")
        monkeypatch.setattr("server.pty.shells.shutil.which", lambda name: None)
        assert get_default_shell() == "cmd.exe"

    def test_posix_uses_shell_env(self, monkeypatch):
        monkeypatch.setattr(sys, "platform", "linux")
        monkeypatch.setenv("SHELL", "/usr/bin/zsh")
        assert get_default_shell() == "/usr/bin/zsh"

    def test_posix_falls_back_to_bin_sh(self, monkeypatch):
        monkeypatch.setattr(sys, "platform", "linux")
        monkeypatch.delenv("SHELL", raising=False)
        with patch("os.path.exists", side_effect=lambda p: p == "/bin/sh"):
            assert get_default_shell() == "/bin/sh"

    def test_posix_falls_back_to_bin_bash(self, monkeypatch):
        monkeypatch.setattr(sys, "platform", "linux")
        monkeypatch.delenv("SHELL", raising=False)
        with patch("os.path.exists", side_effect=lambda p: p == "/bin/bash"):
            assert get_default_shell() == "/bin/bash"


# ---------------------------------------------------------------------------
# Backend selection
# ---------------------------------------------------------------------------


class TestCreateBackend:
    def test_windows_selects_winpty_backend(self, monkeypatch):
        monkeypatch.setattr(sys, "platform", "win32")
        with patch.object(backends, "winpty", MagicMock()):
            backend = create_backend()
        assert isinstance(backend, WinPtyBackend)

    def test_posix_selects_ptyprocess_backend(self, monkeypatch):
        monkeypatch.setattr(sys, "platform", "linux")
        with patch.object(backends, "PtyProcessUnicode", MagicMock()):
            backend = create_backend()
        assert isinstance(backend, PosixPtyBackend)

    def test_windows_without_pywinpty_raises_actionable_error(self, monkeypatch):
        monkeypatch.setattr(sys, "platform", "win32")
        with patch.object(backends, "winpty", None):
            with pytest.raises(RuntimeError, match="pywinpty is required on Windows"):
                create_backend()

    def test_posix_without_ptyprocess_raises_actionable_error(self, monkeypatch):
        monkeypatch.setattr(sys, "platform", "linux")
        with patch.object(backends, "PtyProcessUnicode", None):
            with pytest.raises(RuntimeError, match="ptyprocess"):
                create_backend()


# ---------------------------------------------------------------------------
# WinPtyBackend (mocked winpty module, pywinpty 3.x API)
# ---------------------------------------------------------------------------


@pytest.fixture
def winpty_env():
    """Patch server.pty.backends.winpty with a mock; return (module, pty_instance)."""
    module = MagicMock()
    pty_instance = MagicMock()
    module.PTY.return_value = pty_instance
    with patch.object(backends, "winpty", module):
        yield module, pty_instance


def _spawned(backend: WinPtyBackend) -> WinPtyBackend:
    """Spawn the mocked backend so backend._pty is the mock PTY instance."""
    with patch(
        "server.pty.backends.shutil.which", return_value=r"C:\pwsh\pwsh.exe"
    ):
        backend.spawn([r"C:\pwsh\pwsh.exe"], cwd=None, env=None, cols=80, rows=24)
    return backend


class TestWinPtyBackend:
    def test_init_without_winpty_raises(self):
        with patch.object(backends, "winpty", None):
            with pytest.raises(RuntimeError, match="pip install pywinpty"):
                WinPtyBackend()

    def test_spawn_resolves_executable_path_and_size_order(self, winpty_env):
        module, pty_instance = winpty_env
        backend = WinPtyBackend()
        with patch(
            "server.pty.backends.shutil.which",
            return_value=r"C:\pwsh\pwsh.exe",
        ) as mock_which:
            backend.spawn(
                [r"C:\pwsh\pwsh.exe"], cwd=None, env=None, cols=100, rows=30
            )
        mock_which.assert_called_once_with(r"C:\pwsh\pwsh.exe")
        # pywinpty 3.x: size goes to the CONSTRUCTOR, as (cols, rows)
        module.PTY.assert_called_once_with(100, 30)
        pty_instance.spawn.assert_called_once_with(
            r"C:\pwsh\pwsh.exe", cmdline=None, cwd=None, env=None
        )

    def test_spawn_joins_extra_args_into_cmdline(self, winpty_env):
        module, pty_instance = winpty_env
        backend = WinPtyBackend()
        with patch(
            "server.pty.backends.shutil.which",
            return_value=r"C:\Windows\System32\WindowsPowerShell\v1.0\powershell.exe",
        ):
            backend.spawn(
                ["powershell.exe", "-NoProfile"],
                cwd=r"C:\work",
                env={"TERM": "xterm-256color"},
                cols=80,
                rows=24,
            )
        pty_instance.spawn.assert_called_once_with(
            r"C:\Windows\System32\WindowsPowerShell\v1.0\powershell.exe",
            cmdline=" -NoProfile",
            cwd=r"C:\work",
            env="TERM=xterm-256color\0",
        )

    def test_spawn_converts_env_dict_to_nul_string(self, winpty_env):
        _, pty_instance = winpty_env
        backend = WinPtyBackend()
        with patch(
            "server.pty.backends.shutil.which", return_value=r"C:\pwsh\pwsh.exe"
        ):
            backend.spawn(
                [r"C:\pwsh\pwsh.exe"],
                cwd=None,
                env={"A": "1", "B": "2"},
                cols=80,
                rows=24,
            )
        _, kwargs = pty_instance.spawn.call_args
        assert kwargs["env"] == "A=1\0B=2\0"

    def test_spawn_passes_none_env_through(self, winpty_env):
        _, pty_instance = winpty_env
        backend = WinPtyBackend()
        with patch(
            "server.pty.backends.shutil.which", return_value=r"C:\pwsh\pwsh.exe"
        ):
            backend.spawn([r"C:\pwsh\pwsh.exe"], cwd=None, env=None, cols=80, rows=24)
        _, kwargs = pty_instance.spawn.call_args
        assert kwargs["env"] is None

    def test_spawn_missing_shell_raises_filenotfound(self, winpty_env):
        backend = WinPtyBackend()
        with patch("server.pty.backends.shutil.which", return_value=None):
            with pytest.raises(FileNotFoundError, match="not found"):
                backend.spawn(["definitely-not-a-shell.exe"], None, None, 80, 24)

    def test_spawn_empty_argv_raises(self, winpty_env):
        backend = WinPtyBackend()
        with pytest.raises(ValueError):
            backend.spawn([], None, None, 80, 24)

    def test_read_is_non_blocking_and_returns_data(self, winpty_env):
        _, pty_instance = winpty_env
        pty_instance.read.return_value = "hello"
        backend = _spawned(WinPtyBackend())
        assert backend.read(4096) == "hello"
        pty_instance.read.assert_called_once_with(blocking=False)

    def test_read_returns_empty_string_when_no_data(self, winpty_env):
        _, pty_instance = winpty_env
        pty_instance.read.return_value = ""
        pty_instance.iseof.return_value = False
        backend = _spawned(WinPtyBackend())
        assert backend.read() == ""

    def test_read_raises_eoferror_at_eof(self, winpty_env):
        _, pty_instance = winpty_env
        pty_instance.read.return_value = ""
        pty_instance.iseof.return_value = True
        backend = _spawned(WinPtyBackend())
        with pytest.raises(EOFError):
            backend.read()

    def test_resize_calls_set_size(self, winpty_env):
        _, pty_instance = winpty_env
        backend = _spawned(WinPtyBackend())
        backend.resize(120, 40)
        pty_instance.set_size.assert_called_once_with(120, 40)

    def test_is_alive_and_exitstatus(self, winpty_env):
        _, pty_instance = winpty_env
        pty_instance.isalive.return_value = True
        pty_instance.get_exitstatus.return_value = None
        backend = _spawned(WinPtyBackend())
        assert backend.is_alive() is True
        assert backend.exitstatus is None

        pty_instance.isalive.return_value = False
        pty_instance.get_exitstatus.return_value = 0
        assert backend.is_alive() is False
        assert backend.exitstatus == 0

    def test_send_signal_sigint_writes_ctrl_c(self, winpty_env):
        _, pty_instance = winpty_env
        backend = _spawned(WinPtyBackend())
        backend.send_signal(signal.SIGINT)
        pty_instance.write.assert_called_once_with("\x03")

    def test_send_signal_other_signals_ignored(self, winpty_env):
        _, pty_instance = winpty_env
        backend = _spawned(WinPtyBackend())
        backend.send_signal(signal.SIGTERM)
        pty_instance.write.assert_not_called()

    def test_teardown_sends_exit_then_cancel_io(self, winpty_env):
        _, pty_instance = winpty_env
        # isalive(): first check True (shell running) → after 'exit' False
        pty_instance.isalive.side_effect = [True, False]
        backend = _spawned(WinPtyBackend())
        backend.teardown()
        pty_instance.write.assert_called_once_with("exit\r")
        pty_instance.cancel_io.assert_called_once()
        assert backend._pty is None

    def test_teardown_without_spawn_is_noop(self, winpty_env):
        backend = WinPtyBackend()
        backend.teardown()  # must not raise

    def test_teardown_swallows_errors(self, winpty_env):
        _, pty_instance = winpty_env
        pty_instance.isalive.side_effect = RuntimeError("boom")
        pty_instance.cancel_io.side_effect = RuntimeError("boom")
        backend = _spawned(WinPtyBackend())
        backend.teardown()  # must not raise
        assert backend._pty is None


# ---------------------------------------------------------------------------
# PTYSession with a mocked backend (public API contract)
# ---------------------------------------------------------------------------


@pytest.fixture
def mock_backend():
    return MagicMock(spec=PtyBackend)


@pytest.fixture
def session_with_backend(mock_backend, monkeypatch):
    monkeypatch.setattr(
        "server.pty.session.create_backend", lambda: mock_backend
    )
    return mock_backend


class TestPTYSessionWithMockBackend:
    def test_start_spawns_without_login_flag_on_windows(
        self, session_with_backend, monkeypatch, tmp_path
    ):
        monkeypatch.setattr(sys, "platform", "win32")
        session = PTYSession(
            shell=r"C:\pwsh\pwsh.exe", cwd=str(tmp_path), cols=100, rows=30
        )
        session.start()
        session_with_backend.spawn.assert_called_once()
        args, kwargs = session_with_backend.spawn.call_args
        assert args[0] == [r"C:\pwsh\pwsh.exe"]  # no "-l" on Windows
        assert kwargs["cwd"] == str(tmp_path)
        assert kwargs["cols"] == 100
        assert kwargs["rows"] == 30
        assert kwargs["env"]["TERM"] == "xterm-256color"

    def test_start_adds_login_flag_on_posix(
        self, session_with_backend, monkeypatch, tmp_path
    ):
        monkeypatch.setattr(sys, "platform", "linux")
        session = PTYSession(shell="/bin/bash", cwd=str(tmp_path))
        session.start()
        args, _ = session_with_backend.spawn.call_args
        assert args[0] == ["/bin/bash", "-l"]

    def test_start_twice_raises(self, session_with_backend, tmp_path):
        session = PTYSession(shell="pwsh", cwd=str(tmp_path))
        session.start()
        with pytest.raises(RuntimeError, match="already started"):
            session.start()

    def test_write_delegates_to_backend(self, session_with_backend, tmp_path):
        session = PTYSession(shell="pwsh", cwd=str(tmp_path))
        session.start()
        session.write("dir\r")
        session_with_backend.write.assert_called_once_with("dir\r")

    def test_write_after_close_raises(self, session_with_backend, tmp_path):
        session = PTYSession(shell="pwsh", cwd=str(tmp_path))
        session.start()
        session.close()
        with pytest.raises(RuntimeError, match="not running"):
            session.write("x")

    def test_read_returns_backend_data(self, session_with_backend, tmp_path):
        session_with_backend.read.return_value = "output"
        session = PTYSession(shell="pwsh", cwd=str(tmp_path))
        session.start()
        assert session.read(4096) == "output"
        session_with_backend.read.assert_called_once_with(4096)

    def test_read_returns_empty_string_without_backend(self, tmp_path):
        session = PTYSession(shell="pwsh", cwd=str(tmp_path))
        assert session.read() == ""

    def test_read_eof_marks_session_closed(self, session_with_backend, tmp_path):
        session_with_backend.read.side_effect = EOFError("eof")
        session = PTYSession(shell="pwsh", cwd=str(tmp_path))
        session.start()
        assert session.read() == ""
        assert session._closed is True
        # Subsequent reads short-circuit without touching the backend
        session_with_backend.read.reset_mock()
        assert session.read() == ""
        session_with_backend.read.assert_not_called()

    def test_read_swallows_other_exceptions(self, session_with_backend, tmp_path):
        session_with_backend.read.side_effect = OSError("boom")
        session = PTYSession(shell="pwsh", cwd=str(tmp_path))
        session.start()
        assert session.read() == ""
        assert session._closed is False

    def test_resize_updates_state_and_delegates(
        self, session_with_backend, tmp_path
    ):
        session = PTYSession(shell="pwsh", cwd=str(tmp_path))
        session.start()
        session.resize(120, 40)
        assert (session.cols, session.rows) == (120, 40)
        session_with_backend.resize.assert_called_once_with(120, 40)

    def test_is_alive_reflects_backend(self, session_with_backend, tmp_path):
        session = PTYSession(shell="pwsh", cwd=str(tmp_path))
        assert session.is_alive() is False
        session.start()
        session_with_backend.is_alive.return_value = True
        assert session.is_alive() is True

    def test_get_exit_code(self, session_with_backend, tmp_path):
        session = PTYSession(shell="pwsh", cwd=str(tmp_path))
        assert session.get_exit_code() is None
        session.start()
        session_with_backend.exitstatus = 3
        assert session.get_exit_code() == 3

    def test_close_teardowns_and_resets(self, session_with_backend, tmp_path):
        session = PTYSession(shell="pwsh", cwd=str(tmp_path))
        session.start()
        session.close()
        session_with_backend.teardown.assert_called_once()
        assert session._backend is None
        assert session.is_alive() is False
        assert session.read() == ""

    def test_close_is_idempotent(self, session_with_backend, tmp_path):
        session = PTYSession(shell="pwsh", cwd=str(tmp_path))
        session.start()
        session.close()
        session.close()  # must not raise
        session_with_backend.teardown.assert_called_once()

    def test_close_swallows_teardown_errors(self, session_with_backend, tmp_path):
        session_with_backend.teardown.side_effect = RuntimeError("boom")
        session = PTYSession(shell="pwsh", cwd=str(tmp_path))
        session.start()
        session.close()  # must not raise
        assert session._backend is None

    def test_interrupt_sends_sigint(self, session_with_backend, tmp_path):
        session = PTYSession(shell="pwsh", cwd=str(tmp_path))
        session.start()
        session.interrupt()
        session_with_backend.send_signal.assert_called_once_with(signal.SIGINT)

    def test_to_dict_contract(self, session_with_backend, tmp_path):
        session = PTYSession(
            shell="pwsh", cwd=str(tmp_path), cols=90, rows=25
        )
        session.start()
        session_with_backend.is_alive.return_value = True
        data = session.to_dict()
        assert data["shell"] == "pwsh"
        assert data["cwd"] == str(tmp_path)
        assert data["cols"] == 90
        assert data["rows"] == 25
        assert data["is_alive"] is True
        assert "id" in data and "created_at" in data


# ---------------------------------------------------------------------------
# Live ConPTY smoke test (Windows only)
# ---------------------------------------------------------------------------


@pytest.mark.skipif(sys.platform != "win32", reason="ConPTY live test is Windows-only")
def test_live_pty_session_powershell(tmp_path):
    """Spawn a real PowerShell via ConPTY, run echo, resize, tear down."""
    pytest.importorskip("winpty", reason="pywinpty not installed in this interpreter")

    import shutil

    shell = shutil.which("powershell.exe") or shutil.which("pwsh.exe")
    if shell is None:
        pytest.skip("No PowerShell available")

    # Split the marker so the terminal's own input echo cannot satisfy the
    # assertion — only the command OUTPUT contains it contiguously.
    part_a = "LIVEPTY"
    part_b = uuid4().hex
    marker = part_a + part_b

    session = PTYSession(shell=shell, cwd=str(tmp_path), cols=80, rows=24)
    session.start()
    buf = ""
    try:
        assert session.is_alive()

        session.write(f'Write-Output ("{part_a}" + "{part_b}")\r')
        deadline = time.monotonic() + 30
        while marker not in buf and time.monotonic() < deadline:
            buf += session.read(4096)
            if marker not in buf:
                time.sleep(0.1)
        assert marker in buf, f"marker not found in PTY output: {buf[-500:]!r}"

        session.resize(100, 30)
        assert (session.cols, session.rows) == (100, 30)
        assert session.is_alive()
    finally:
        session.close()

    assert session._backend is None
    assert session.is_alive() is False
