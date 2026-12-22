#!/usr/bin/env python3
"""
Tests for the cross-platform TTY stdin helper
=============================================

Covers ``server/services/tty_compat.py`` — the replacement for the
Unix-only ``pty.openpty()`` hack that used to be inlined in
``agent_service.py`` (and crashed on Windows with ModuleNotFoundError).

Coverage:
- Windows branch yields ``subprocess.DEVNULL`` and never touches ``pty``
- POSIX branch yields an int fd and closes BOTH master and slave fds on
  exit (the old inline code leaked master_fd at two call sites)
- POSIX branch still closes fds when the body raises
- Real pty on POSIX: yielded fd is usable inside the block, closed after
- Integration: spawning a real process with the helper works on the
  current platform
"""

import asyncio
import os
import subprocess
import sys
import types
from pathlib import Path

import pytest

# Add web-server to path so we can import server modules
sys.path.insert(0, str(Path(__file__).parent.parent / "apps" / "web-server"))

from server.services.tty_compat import agent_tty_stdin  # noqa: E402


def _install_fake_pty(monkeypatch: pytest.MonkeyPatch, closed: list[int]) -> list[int]:
    """Patch ``sys.platform`` to linux and inject a fake ``pty`` module.

    Returns the list of fds ``openpty`` "allocated" (master, slave).
    ``os.close`` is patched to record closes instead of really closing.
    """
    opened: list[int] = []

    fake_pty = types.ModuleType("pty")

    def fake_openpty() -> tuple[int, int]:
        opened.extend([9001, 9002])  # master, slave
        return 9001, 9002

    fake_pty.openpty = fake_openpty
    monkeypatch.setattr(sys, "platform", "linux")
    monkeypatch.setitem(sys.modules, "pty", fake_pty)
    monkeypatch.setattr(os, "close", closed.append)
    return opened


class TestWindowsBranch:
    """Windows must not import pty and must yield DEVNULL."""

    def test_yields_devnull_without_touching_pty(self, monkeypatch: pytest.MonkeyPatch) -> None:
        closed: list[int] = []
        opened = _install_fake_pty(monkeypatch, closed)
        # Force the Windows branch even when tests run on POSIX CI runners.
        monkeypatch.setattr(sys, "platform", "win32")

        with agent_tty_stdin() as stdin_arg:
            # On Windows DEVNULL is an int sentinel (-3), so compare by value.
            assert stdin_arg == subprocess.DEVNULL

        assert opened == [], "pty.openpty() must not be called on Windows"
        assert closed == [], "no fds to close on Windows"


class TestPosixBranch:
    """POSIX branch behaviour (exercised via a fake pty on any platform)."""

    def test_yields_slave_fd_and_closes_both_fds(self, monkeypatch: pytest.MonkeyPatch) -> None:
        closed: list[int] = []
        opened = _install_fake_pty(monkeypatch, closed)

        with agent_tty_stdin() as stdin_arg:
            assert isinstance(stdin_arg, int)
            assert stdin_arg == 9002  # slave fd

        assert opened == [9001, 9002]
        # Both ends released: slave first, then master (old code leaked master).
        assert closed == [9002, 9001]

    def test_closes_fds_when_body_raises(self, monkeypatch: pytest.MonkeyPatch) -> None:
        closed: list[int] = []
        _install_fake_pty(monkeypatch, closed)

        with pytest.raises(RuntimeError, match="boom"):
            with agent_tty_stdin() as stdin_arg:
                assert isinstance(stdin_arg, int)
                raise RuntimeError("boom")

        assert closed == [9002, 9001]


@pytest.mark.skipif(not hasattr(os, "openpty"), reason="requires a real POSIX pty")
class TestRealPty:
    """Real pty allocation on POSIX systems."""

    def test_real_fd_is_usable_inside_block_and_closed_after(self) -> None:
        with agent_tty_stdin() as stdin_arg:
            assert isinstance(stdin_arg, int)
            # fd must be valid (and refer to a terminal) while the block runs
            st = os.fstat(stdin_arg)
            assert st is not None

        # After the context exits the parent's copy is closed → fstat fails
        with pytest.raises(OSError):
            os.fstat(stdin_arg)


class TestIntegration:
    """Spawn a real process through the helper on the current platform."""

    @pytest.mark.asyncio
    async def test_spawn_process_with_helper_stdout(self) -> None:
        with agent_tty_stdin() as stdin_arg:
            proc = await asyncio.create_subprocess_exec(
                sys.executable,
                "-c",
                "print('ok')",
                stdin=stdin_arg,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
            )

        stdout, _stderr = await proc.communicate()
        assert proc.returncode == 0
        assert stdout.strip() == b"ok"


class TestAgentServiceRegression:
    """Guard: agent_service.py must not use the Unix-only pty module again."""

    def test_agent_service_has_no_pty_usage(self) -> None:
        source = (
            Path(__file__).resolve().parent.parent
            / "apps" / "web-server" / "server" / "services" / "agent_service.py"
        ).read_text(encoding="utf-8")

        assert "import pty" not in source
        assert "openpty" not in source
        assert "agent_tty_stdin" in source
