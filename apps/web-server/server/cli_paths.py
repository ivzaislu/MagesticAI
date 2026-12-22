"""
Cross-platform CLI binary resolution.

One resolution strategy for Windows and Linux:

1. ``shutil.which`` — fast PATH lookup (on Windows it honors PATHEXT, so
   npm ``.cmd`` shims like ``claude.cmd`` are found when npm's dir is on PATH).
2. POSIX only: login-shell fallback (``bash -l -c "which <name>"``), because
   PATH may be set in .bashrc/.profile and invisible to the server process.
3. Well-known install locations, platform-specific (plus optional extras).

Windows never requires a login shell; POSIX behaviour is unchanged.
Callers must handle ``None`` (CLI not found) by skipping gracefully.
"""

import os
import shlex
import shutil
import subprocess
import sys
from pathlib import Path


def windows_cli_candidates(name: str) -> list[Path]:
    """Well-known Windows install locations for a CLI named *name*."""
    candidates: list[Path] = []
    appdata = os.environ.get("APPDATA")
    if appdata:
        # npm global prefix (e.g. %APPDATA%\npm\claude.cmd after `npm i -g`)
        npm_dir = Path(appdata) / "npm"
        for suffix in (".cmd", ".exe", ".ps1", ""):
            candidates.append(npm_dir / f"{name}{suffix}")
    localappdata = os.environ.get("LOCALAPPDATA")
    if localappdata:
        # winget per-user shims
        candidates.append(
            Path(localappdata) / "Microsoft" / "WinGet" / "Links" / f"{name}.exe"
        )
    return candidates


def posix_cli_candidates(name: str) -> list[Path]:
    """Well-known POSIX install locations for a CLI named *name*."""
    home = Path.home()
    return [
        home / ".local" / "bin" / name,
        Path("/usr/local/bin") / name,
        Path("/opt/homebrew/bin") / name,
        Path("/usr/bin") / name,
    ]


def _login_shell_which(name: str) -> str | None:
    """POSIX-only: ask a login shell for the binary path."""
    try:
        result = subprocess.run(
            ["bash", "-l", "-c", f"which {shlex.quote(name)}"],
            capture_output=True,
            text=True,
            timeout=5,
        )
        if result.returncode == 0 and result.stdout.strip():
            return result.stdout.strip()
    except (subprocess.SubprocessError, OSError):
        pass
    return None


def resolve_cli_binary(
    name: str, extra_candidates: list[Path] | None = None
) -> str | None:
    """Resolve *name* to an executable path, or None when not found.

    Resolution order (POSIX behaviour preserved):

    1. ``shutil.which`` — no shell, no login profile.
    2. POSIX only: ``bash -l -c "which <name>"`` login-shell fallback.
    3. Well-known install locations (platform-specific) plus
       *extra_candidates*, in the given order.
    """
    found = shutil.which(name)
    if found:
        return found

    if sys.platform != "win32":
        login_path = _login_shell_which(name)
        if login_path:
            return login_path

    candidates: list[Path] = list(extra_candidates or [])
    if sys.platform == "win32":
        candidates.extend(windows_cli_candidates(name))
    else:
        candidates.extend(posix_cli_candidates(name))

    for candidate in candidates:
        try:
            if candidate.is_file():
                return str(candidate)
        except OSError:
            continue

    return None
