"""
Platform-specific PTY backends.

Two implementations of the common :class:`PtyBackend` interface:

- :class:`PosixPtyBackend` — `ptyprocess <https://pypi.org/project/ptyprocess/>`_
  (forkpty/openpty based) for Linux/macOS.
- :class:`WinPtyBackend` — `pywinpty <https://pypi.org/project/pywinpty/>`_
  (ConPTY/winpty based) for Windows. Requires ``pywinpty``
  (``pip install pywinpty``); ``ptyprocess`` cannot run on Windows.

:func:`create_backend` picks the implementation for the current platform.
"""

import select
import shutil
import signal
import subprocess
import sys
import time
from abc import ABC, abstractmethod
from typing import Optional, Sequence

# ptyprocess is POSIX-only: on Windows the package is not installed and
# importing it fails (it uses fcntl/select semantics unavailable there).
try:
    from ptyprocess import PtyProcessUnicode
except ImportError:  # pragma: no cover - platform dependent
    PtyProcessUnicode = None

# pywinpty is Windows-only.
try:
    import winpty
except ImportError:  # pragma: no cover - platform dependent
    winpty = None


class PtyBackend(ABC):
    """Common interface for platform PTY backends.

    Contract (mirrors what ``PTYSession`` and the WebSocket terminal
    route need):

    - ``read()`` is non-blocking and returns an empty string when no
      output is currently available;
    - ``read()`` raises ``EOFError`` once the child output stream has
      ended;
    - ``exitstatus`` is ``None`` while the child is still running.
    """

    @abstractmethod
    def spawn(
        self,
        argv: Sequence[str],
        cwd: Optional[str],
        env: Optional[dict],
        cols: int,
        rows: int,
    ) -> None:
        """Start the process attached to a new PTY of the given size."""

    @abstractmethod
    def write(self, data: str) -> None:
        """Write user input to the PTY."""

    @abstractmethod
    def read(self, size: int = 4096) -> str:
        """Read pending terminal output; ``""`` when nothing is available.

        Raises ``EOFError`` when the output stream has ended.
        """

    @abstractmethod
    def resize(self, cols: int, rows: int) -> None:
        """Resize the terminal."""

    @abstractmethod
    def is_alive(self) -> bool:
        """Whether the child process is still running."""

    @property
    @abstractmethod
    def exitstatus(self) -> Optional[int]:
        """Exit status of the child, or ``None`` while it is running."""

    @abstractmethod
    def terminate(self, force: bool = True) -> None:
        """Terminate the child process."""

    @abstractmethod
    def send_signal(self, sig: int) -> None:
        """Deliver a signal (best effort on Windows — see WinPtyBackend)."""

    @abstractmethod
    def teardown(self) -> None:
        """Release all PTY resources; safe to call more than once."""


class PosixPtyBackend(PtyBackend):
    """ptyprocess-based backend for Linux/macOS."""

    def __init__(self):
        if PtyProcessUnicode is None:
            raise RuntimeError(
                "ptyprocess package is required on POSIX systems. "
                "Install with: pip install ptyprocess"
            )
        self._pty = None

    def spawn(
        self,
        argv: Sequence[str],
        cwd: Optional[str],
        env: Optional[dict],
        cols: int,
        rows: int,
    ) -> None:
        self._pty = PtyProcessUnicode.spawn(
            list(argv),
            dimensions=(rows, cols),
            cwd=cwd,
            env=env,
        )

    def write(self, data: str) -> None:
        self._pty.write(data)

    def read(self, size: int = 4096) -> str:
        # Non-blocking: only read when the fd actually has data ready.
        # EOFError from ptyprocess propagates — PTYSession turns it into
        # the "empty string + mark closed" semantics.
        if select.select([self._pty.fd], [], [], 0)[0]:
            return self._pty.read(size)
        return ""

    def resize(self, cols: int, rows: int) -> None:
        self._pty.setwinsize(rows, cols)

    def is_alive(self) -> bool:
        return self._pty.isalive()

    @property
    def exitstatus(self) -> Optional[int]:
        return self._pty.exitstatus

    def terminate(self, force: bool = True) -> None:
        if self._pty is not None and self._pty.isalive():
            self._pty.terminate(force=force)

    def send_signal(self, sig: int) -> None:
        self._pty.kill(sig)

    def teardown(self) -> None:
        if self._pty is not None:
            try:
                self.terminate(force=True)
            except Exception:
                pass
            self._pty = None


class WinPtyBackend(PtyBackend):
    """pywinpty (ConPTY) backend for Windows.

    Targets the pywinpty 3.x API, which differs from older docs:

    - ``PTY(cols, rows)`` — size goes to the constructor;
    - ``spawn(appname, cmdline=None, cwd=None, env=None)`` — *appname*
      must be an executable **path** (a bare name or a string with
      embedded arguments raises ``WinptyError``); extra arguments go
      into the separate *cmdline* string;
    - ``read(blocking=False)`` — returns ``str``, takes no size
      argument;
    - ``env`` must be a NUL-separated ``"KEY=VALUE\\0..."`` string (a
      dict raises ``TypeError``);
    - there is **no** ``close()`` — teardown goes through
      ``cancel_io()``.
    """

    #: How long teardown waits for the shell to exit on its own before
    #: forcing it via ``cancel_io()``.
    TEARDOWN_GRACE_SECONDS = 1.0

    def __init__(self):
        if winpty is None:
            raise RuntimeError(
                "pywinpty is required on Windows (pip install pywinpty)"
            )
        self._pty = None

    def spawn(
        self,
        argv: Sequence[str],
        cwd: Optional[str],
        env: Optional[dict],
        cols: int,
        rows: int,
    ) -> None:
        if not argv:
            raise ValueError("argv must not be empty")

        # pywinpty needs a resolved executable path, not a bare name.
        appname = shutil.which(argv[0])
        if appname is None:
            raise FileNotFoundError(
                f"Shell or command not found: {argv[0]!r}. Pass a path to "
                "an existing executable or add it to PATH."
            )

        # Extra arguments go into a separate cmdline string (the shim in
        # pywinpty.ptyprocess prepends a space and quotes as needed).
        cmdline = (
            " " + subprocess.list2cmdline(list(argv[1:]))
            if len(argv) > 1
            else None
        )

        # pywinpty 3.x expects env as a NUL-separated "KEY=VALUE\0..."
        # string — passing a dict raises TypeError.
        if env is not None:
            env = "".join(f"{key}={value}\0" for key, value in env.items())

        self._pty = winpty.PTY(cols, rows)
        self._pty.spawn(appname, cmdline=cmdline, cwd=cwd, env=env)

    def write(self, data: str) -> None:
        self._pty.write(data)

    def read(self, size: int = 4096) -> str:
        # pywinpty's read() has no size parameter — it returns whatever
        # is currently buffered (possibly ""). blocking=False keeps the
        # call non-blocking.
        data = self._pty.read(blocking=False)
        if data:
            return data
        if self._pty.iseof():
            raise EOFError("PTY stream has reached EOF")
        return ""

    def resize(self, cols: int, rows: int) -> None:
        self._pty.set_size(cols, rows)

    def is_alive(self) -> bool:
        return self._pty.isalive()

    @property
    def exitstatus(self) -> Optional[int]:
        return self._pty.get_exitstatus()

    def terminate(self, force: bool = True) -> None:
        # ConPTY has no signals; best effort — ask the shell to exit and
        # let teardown()/cancel_io() be the hard stop.
        try:
            if self._pty is not None and self._pty.isalive():
                self._pty.write("exit\r")
        except Exception:
            pass

    def send_signal(self, sig: int) -> None:
        # ConPTY has no POSIX signals. A Ctrl+C keystroke (ETX byte) is
        # the closest equivalent for SIGINT; other signals are ignored.
        if sig == signal.SIGINT:
            try:
                self._pty.write("\x03")
            except Exception:
                pass

    def teardown(self) -> None:
        # pywinpty 3.x PTY has no close(): let the shell exit on its own
        # (bounded grace period), then cancel_io() releases the read/write
        # handles. All steps are best-effort; teardown() must not raise.
        pty = self._pty
        if pty is not None:
            try:
                if pty.isalive():
                    pty.write("exit\r")
                    deadline = time.monotonic() + self.TEARDOWN_GRACE_SECONDS
                    while time.monotonic() < deadline and pty.isalive():
                        time.sleep(0.05)
            except Exception:
                pass
            try:
                pty.cancel_io()
            except Exception:
                pass
        self._pty = None


def create_backend() -> PtyBackend:
    """Return the PTY backend appropriate for the current platform.

    Raises ``RuntimeError`` with an actionable message when the required
    package for the platform is missing.
    """
    if sys.platform == "win32":
        return WinPtyBackend()
    return PosixPtyBackend()
