"""Regression guard: web-server text I/O must never use the locale encoding.

On Windows the default text encoding is cp1251, so any ``Path.read_text()`` /
``Path.write_text()`` / text-mode ``open()`` without an explicit
``encoding="utf-8"`` crashes (or corrupts data) as soon as a spec file,
task log or config contains non-cp1251 characters (em dash, Cyrillic, arrows).

Bug history:
- ``routes/tasks.py`` ``load_spec_metadata`` (fixed in 3f98196, regression
  test ``test_spec_metadata_encoding.py``).
- Whole-web-server sweep: 161 read_text/write_text call sites + 21 text-mode
  ``open()`` calls fixed on branch ``fix/webserver-utf8-reads`` after the
  start-task endpoint died with ``'charmap' codec can't decode byte 0x98``.

This test AST-scans every module under ``apps/web-server/server`` and fails
on any text I/O call missing an explicit encoding.
"""

import ast
from pathlib import Path

import pytest

SERVER_DIR = Path(__file__).resolve().parents[1] / "apps" / "web-server" / "server"

# Text-mode open() with a binary mode marker is fine; without 'b' in the mode
# string (or without a mode at all) it is text mode and needs an encoding.
_TEXT_MODE_OK = {"rb", "rb+", "wb", "wb+", "ab", "ab+", "xb", "xb+"}


def _all_server_modules():
    assert SERVER_DIR.is_dir(), f"web-server directory not found: {SERVER_DIR}"
    return sorted(SERVER_DIR.rglob("*.py"))


def _parse(path: Path) -> ast.Module:
    return ast.parse(path.read_text(encoding="utf-8"), filename=str(path))


def _call_name(node: ast.Call) -> str | None:
    func = node.func
    if isinstance(func, ast.Attribute):
        return func.attr
    if isinstance(func, ast.Name):
        return func.id
    return None


def _keyword(node: ast.Call, name: str) -> ast.arg | None:
    for kw in node.keywords:
        if kw.arg == name:
            return kw
    return None


def _mode_literal(node: ast.Call, index: int = 1) -> str | None:
    """Return the literal value of the mode argument (positional index 1)."""
    if len(node.args) <= index:
        return None  # no mode -> default 'r' (text)
    arg = node.args[index]
    if isinstance(arg, ast.Constant) and isinstance(arg.value, str):
        return arg.value
    return "unknown"  # non-literal mode: be conservative, treat as text


@pytest.mark.parametrize("module", _all_server_modules(), ids=lambda p: str(p.relative_to(SERVER_DIR.parent)))
def test_no_locale_encoding_text_io(module: Path):
    """Every read_text/write_text/open(text-mode) call must set encoding explicitly."""
    tree = _parse(module)
    violations: list[str] = []

    for node in ast.walk(tree):
        if not isinstance(node, ast.Call):
            continue
        name = _call_name(node)
        lineno = node.lineno

        if name in ("read_text", "write_text"):
            # pathlib methods: encoding must be an explicit keyword
            if _keyword(node, "encoding") is None:
                # read_text with positional args is exotic; still a violation
                violations.append(f"{module.relative_to(SERVER_DIR.parent)}:{lineno}: {name}() without encoding")

        elif name == "open":
            # mode may come positionally (open(path, 'r')) or as keyword
            mode = _mode_literal(node, index=1) if len(node.args) > 1 else None
            if mode is None:
                mode_kw = _keyword(node, "mode")
                if mode_kw is not None and isinstance(mode_kw.value, ast.Constant):
                    mode = mode_kw.value if isinstance(mode_kw.value, str) else "unknown"
            if mode is None:
                mode = "r"  # default
            if mode in _TEXT_MODE_OK:
                continue  # binary mode: encoding is meaningless
            if mode == "unknown" and _keyword(node, "encoding") is None:
                violations.append(
                    f"{module.relative_to(SERVER_DIR.parent)}:{lineno}: open() with non-literal mode without encoding"
                )
                continue
            if mode != "unknown" and _keyword(node, "encoding") is None:
                violations.append(
                    f"{module.relative_to(SERVER_DIR.parent)}:{lineno}: open(..., mode={mode!r}) without encoding"
                )

    assert not violations, "Locale-dependent text I/O found (add encoding='utf-8'):\n" + "\n".join(violations)
