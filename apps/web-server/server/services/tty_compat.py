"""
Cross-platform TTY stdin helper for agent subprocess launches.
==============================================================

``agent_service.py`` spawns our own Python runner scripts
(``apps/backend/run.py``, ``spec_runner.py``) which in turn drive the
Claude Code CLI / SDK. Some Claude CLI versions check whether stdin is a
TTY and abort with "Stream closed" errors when it is not, so on POSIX the
launchers allocate a pseudo-terminal pair and hand the slave end to the
child process.

Windows has no ``pty`` module (``import pty`` raises ModuleNotFoundError),
which previously made every failover/restart and task launch crash on
Windows. The children we spawn here never read stdin themselves — the TTY
requirement only matters inside their own subprocesses — so on Windows we
simply pass ``subprocess.DEVNULL`` as stdin.

Usage::

    with agent_tty_stdin() as stdin_arg:
        proc = await asyncio.create_subprocess_exec(
            *cmd,
            stdin=stdin_arg,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
        )

The context manager must wrap only the ``create_subprocess_exec`` call:
once it returns, the fd/handle has already been duplicated into the child,
so the parent can release its copy immediately.
"""

import os
import subprocess
import sys
from collections.abc import Iterator
from contextlib import contextmanager


@contextmanager
def agent_tty_stdin() -> Iterator[int]:
    """Yield the correct ``stdin`` argument for agent subprocesses.

    POSIX: allocates a pty via ``pty.openpty()`` and yields the slave fd
    (same behaviour as the previous inline hack). Both the master and the
    slave fd are closed when the context exits — previously the master fd
    leaked at two of the four call sites.

    Windows: yields ``subprocess.DEVNULL`` (an int sentinel on Windows,
    ``-3``) because (a) ``pty`` does not exist there and (b) the spawned
    runner scripts do not read stdin.
    """
    if sys.platform == "win32":
        yield subprocess.DEVNULL
        return

    import pty

    master_fd, slave_fd = pty.openpty()
    try:
        yield slave_fd
    finally:
        # After create_subprocess_exec() returns, the fd is already
        # duplicated into the child process, so the parent can close both
        # ends right away (the old code leaked master_fd in two places).
        os.close(slave_fd)
        os.close(master_fd)
