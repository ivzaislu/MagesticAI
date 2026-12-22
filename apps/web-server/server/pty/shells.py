"""
Default shell detection (platform-aware).

Replaces the previously hardcoded ``/bin/bash`` default for new terminal
sessions:

- Windows: first found of ``pwsh.exe`` → ``powershell.exe`` → ``cmd.exe``
  (resolved via :func:`shutil.which`).
- POSIX: ``$SHELL`` env var → ``/bin/sh`` → ``/bin/bash``.
"""

import os
import shutil
import sys

_WINDOWS_SHELL_CANDIDATES = ("pwsh.exe", "powershell.exe", "cmd.exe")
_POSIX_SHELL_FALLBACKS = ("/bin/sh", "/bin/bash")


def get_default_shell() -> str:
    """Return the default shell for new terminal sessions on this platform.

    Windows: resolves ``pwsh.exe``, ``powershell.exe``, then ``cmd.exe``
    via ``shutil.which`` and returns the first match. ``cmd.exe`` is
    present on every Windows installation, so the final fallback is the
    bare name ``"cmd.exe"``.

    POSIX: returns ``$SHELL`` when set, otherwise the first existing of
    ``/bin/sh`` / ``/bin/bash``; falls back to ``"/bin/sh"``.
    """
    if sys.platform == "win32":
        for name in _WINDOWS_SHELL_CANDIDATES:
            found = shutil.which(name)
            if found:
                return found
        return "cmd.exe"

    env_shell = os.environ.get("SHELL")
    if env_shell:
        return env_shell

    for candidate in _POSIX_SHELL_FALLBACKS:
        if os.path.exists(candidate):
            return candidate

    return "/bin/sh"
