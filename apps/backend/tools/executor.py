"""
ToolExecutor — Provider-agnostic local tool execution
======================================================

Executes tool calls (Read, Write, Edit, Bash, Glob, Grep) locally with
security enforcement.  Designed to be reused by any LLM provider that
supports tool/function calling (Ollama, OpenAI-compatible, etc.).

Security layers:
    1. Path boundary — all file paths must resolve within ``working_dir``
    2. Input validation — reuses ``security.tool_input_validator``
    3. Bash allowlist — reuses ``security.hooks.bash_security_hook``

Usage::

    from pathlib import Path
    from tools.executor import ToolExecutor

    executor = ToolExecutor(working_dir=Path("/path/to/project"))
    result = await executor.execute("Read", {"file_path": "src/main.py"})
    print(result.content)   # file contents or error message
    print(result.is_error)  # True if execution failed
"""

from __future__ import annotations

import asyncio
import glob as glob_module
import json
import logging
import re as re_module
import shutil
from datetime import datetime, timezone
from html.parser import HTMLParser
from pathlib import Path
from typing import Any
from urllib.parse import urlparse
from urllib.request import Request, urlopen

from providers.types import ToolResultBlock
from security.tool_input_validator import validate_tool_input

logger = logging.getLogger(__name__)

# ---------------------------------------------------------------------------
# Constants
# ---------------------------------------------------------------------------

_MAX_READ_BYTES = 512 * 1024  # 512 KB max file read
_MAX_GLOB_RESULTS = 200
_MAX_GREP_RESULTS = 100
_DEFAULT_BASH_TIMEOUT = 120  # seconds
_MAX_BASH_TIMEOUT = 600  # seconds
_WEB_FETCH_TIMEOUT = 30  # seconds
_MAX_WEB_FETCH_BYTES = 512 * 1024  # download cap
_MAX_WEB_FETCH_CHARS = 20_000  # text cap after HTML->text conversion


async def _read_with_limit(
    path: Path, max_chars: int, encoding: str = "utf-8"
) -> tuple[str, bool]:
    """Read a text file with a character limit.

    Uses ``f.read(n)`` which reads at most *n* characters, avoiding TOCTOU
    races (no separate stat) and unbounded memory consumption.

    Returns ``(content, was_truncated)``.
    """
    def _do_read() -> tuple[str, bool]:
        with open(path, encoding=encoding, errors="replace") as f:
            data = f.read(max_chars + 1)
            truncated = len(data) > max_chars
            if truncated:
                data = data[:max_chars]
            return data, truncated

    return await asyncio.to_thread(_do_read)


class _TextExtractor(HTMLParser):
    """Minimal HTML -> text extractor (no external dependencies)."""

    _SKIP_TAGS = {"script", "style", "head", "noscript", "svg"}

    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self._pieces: list[str] = []
        self._skip_depth = 0

    def handle_starttag(self, tag: str, attrs: Any) -> None:
        if tag in self._SKIP_TAGS:
            self._skip_depth += 1
        elif tag in ("p", "div", "br", "li", "tr", "h1", "h2", "h3", "h4",
                     "h5", "h6", "pre", "section", "article"):
            self._pieces.append("\n")

    def handle_endtag(self, tag: str) -> None:
        if tag in self._SKIP_TAGS and self._skip_depth > 0:
            self._skip_depth -= 1

    def handle_data(self, data: str) -> None:
        if self._skip_depth == 0 and data.strip():
            self._pieces.append(data)

    def text(self) -> str:
        raw = "".join(self._pieces)
        # Collapse whitespace-heavy noise but keep paragraph breaks
        lines = [re_module.sub(r"[ \t]+", " ", ln).strip() for ln in raw.splitlines()]
        return "\n".join(ln for ln in lines if ln)


class ToolExecutor:
    """Execute tool calls locally with security enforcement.

    All file operations are restricted to ``working_dir`` (path boundary).
    Bash commands are validated through the project's security allowlist.

    Args:
        working_dir: Root directory for all file operations and bash execution.
            File paths that escape this directory are rejected.
        bash_timeout: Default timeout for bash commands in seconds.
        spec_dir: Spec directory for build-state tools (``update_subtask_status``,
            ``get_build_progress``, ``record_gotcha``, ``record_discovery``).
            When ``None`` those tools return an error explaining they are
            unavailable.  Note: the spec dir lives *outside* the project
            worktree, so it is intentionally not bound by the working-dir
            path boundary.
    """

    def __init__(
        self,
        working_dir: Path,
        bash_timeout: int = _DEFAULT_BASH_TIMEOUT,
        spec_dir: Path | None = None,
    ) -> None:
        self._working_dir = working_dir.resolve()
        self._bash_timeout = min(bash_timeout, _MAX_BASH_TIMEOUT)
        self._spec_dir = Path(spec_dir) if spec_dir is not None else None

        # Dispatch table
        self._handlers: dict[str, Any] = {
            "Read": self._exec_read,
            "Write": self._exec_write,
            "Edit": self._exec_edit,
            "Bash": self._exec_bash,
            "Glob": self._exec_glob,
            "Grep": self._exec_grep,
            "WebFetch": self._exec_web_fetch,
            "update_subtask_status": self._exec_update_subtask_status,
            "get_build_progress": self._exec_get_build_progress,
            "record_gotcha": self._exec_record_gotcha,
            "record_discovery": self._exec_record_discovery,
        }

    async def execute(self, tool_name: str, tool_input: dict) -> ToolResultBlock:
        """Execute a tool call and return the result.

        Args:
            tool_name: Tool identifier (Read, Write, Edit, Bash, Glob, Grep).
            tool_input: Tool parameters dict.

        Returns:
            ``ToolResultBlock`` with ``content`` (str) and ``is_error`` (bool).
        """
        # Input validation (reuse existing validator)
        is_valid, error_msg = validate_tool_input(tool_name, tool_input)
        if not is_valid:
            logger.warning("Tool input validation failed: %s", error_msg)
            return ToolResultBlock(content=f"Error: {error_msg}", is_error=True)

        handler = self._handlers.get(tool_name)
        if handler is None:
            return ToolResultBlock(
                content=f"Error: Unknown tool '{tool_name}'. "
                f"Available: {sorted(self._handlers.keys())}",
                is_error=True,
            )

        try:
            return await handler(tool_input)
        except Exception as exc:
            logger.error("Tool %s execution failed: %s", tool_name, exc, exc_info=True)
            return ToolResultBlock(
                content=f"Error executing {tool_name}: {exc}",
                is_error=True,
            )

    # ------------------------------------------------------------------
    # Path security
    # ------------------------------------------------------------------

    def _validate_path(self, file_path: str) -> tuple[Path, str | None]:
        """Resolve and validate a file path is within working_dir.

        Returns:
            (resolved_path, error_message) — error is None if valid.
        """
        try:
            # Handle relative paths by joining with working_dir
            p = Path(file_path)
            if not p.is_absolute():
                p = self._working_dir / p
            resolved = p.resolve()
        except (ValueError, OSError) as exc:
            return Path(), f"Invalid path '{file_path}': {exc}"

        # Check path boundary
        try:
            resolved.relative_to(self._working_dir)
        except ValueError:
            return Path(), (
                f"Path '{file_path}' resolves to '{resolved}' which is outside "
                f"the project directory '{self._working_dir}'. Access denied."
            )

        return resolved, None

    # ------------------------------------------------------------------
    # Tool handlers
    # ------------------------------------------------------------------

    async def _exec_read(self, tool_input: dict) -> ToolResultBlock:
        """Read file with line numbers (cat -n style)."""
        file_path = tool_input["file_path"]
        offset = tool_input.get("offset", 1)  # 1-based
        limit = tool_input.get("limit")

        resolved, error = self._validate_path(file_path)
        if error:
            return ToolResultBlock(content=error, is_error=True)

        if not resolved.is_file():
            return ToolResultBlock(
                content=f"File not found: {file_path}", is_error=True
            )

        try:
            content, truncated = await _read_with_limit(resolved, _MAX_READ_BYTES)
        except PermissionError:
            return ToolResultBlock(
                content=f"Permission denied: {file_path}", is_error=True
            )

        lines = content.splitlines()

        # Apply offset/limit (offset is 1-based)
        start = max(0, offset - 1)
        if limit:
            end = start + limit
        else:
            end = len(lines)

        numbered = []
        for i, line in enumerate(lines[start:end], start=start + 1):
            numbered.append(f"{i:>6}\t{line}")

        result_text = "\n".join(numbered)
        if truncated:
            result_text += (
                f"\n\n[Truncated: file exceeded {_MAX_READ_BYTES:,} character limit. "
                "Use offset and limit to read specific portions.]"
            )
        return ToolResultBlock(content=result_text)

    async def _exec_write(self, tool_input: dict) -> ToolResultBlock:
        """Write content to a file, creating parent dirs if needed."""
        file_path = tool_input["file_path"]
        content = tool_input["content"]

        resolved, error = self._validate_path(file_path)
        if error:
            return ToolResultBlock(content=error, is_error=True)

        try:
            resolved.parent.mkdir(parents=True, exist_ok=True)
            await asyncio.to_thread(resolved.write_text, content, "utf-8")
        except PermissionError:
            return ToolResultBlock(
                content=f"Permission denied: {file_path}", is_error=True
            )

        return ToolResultBlock(
            content=f"Successfully wrote {len(content)} bytes to {file_path}"
        )

    async def _exec_edit(self, tool_input: dict) -> ToolResultBlock:
        """Find-and-replace in a file (first occurrence)."""
        file_path = tool_input["file_path"]
        old_string = tool_input["old_string"]
        new_string = tool_input["new_string"]

        resolved, error = self._validate_path(file_path)
        if error:
            return ToolResultBlock(content=error, is_error=True)

        if not resolved.is_file():
            return ToolResultBlock(
                content=f"File not found: {file_path}", is_error=True
            )

        try:
            content = await asyncio.to_thread(resolved.read_text, "utf-8", "replace")
        except PermissionError:
            return ToolResultBlock(
                content=f"Permission denied reading: {file_path}", is_error=True
            )

        count = content.count(old_string)
        if count == 0:
            return ToolResultBlock(
                content=f"old_string not found in {file_path}. "
                "Ensure the string matches exactly (including whitespace).",
                is_error=True,
            )

        # Replace first occurrence
        new_content = content.replace(old_string, new_string, 1)

        try:
            await asyncio.to_thread(resolved.write_text, new_content, "utf-8")
        except PermissionError:
            return ToolResultBlock(
                content=f"Permission denied writing: {file_path}", is_error=True
            )

        return ToolResultBlock(
            content=f"Successfully edited {file_path} "
            f"(replaced 1 of {count} occurrence{'s' if count > 1 else ''})"
        )

    async def _exec_bash(self, tool_input: dict) -> ToolResultBlock:
        """Run a bash command with security validation."""
        command = tool_input["command"]
        timeout = min(
            tool_input.get("timeout", self._bash_timeout),
            _MAX_BASH_TIMEOUT,
        )

        # Security: validate via bash_security_hook
        try:
            from security.hooks import bash_security_hook

            hook_result = await bash_security_hook(
                input_data={
                    "tool_name": "Bash",
                    "tool_input": {"command": command},
                    "cwd": str(self._working_dir),
                },
            )
            if hook_result.get("decision") == "block":
                reason = hook_result.get("reason", "Command blocked by security policy")
                return ToolResultBlock(
                    content=f"Security: {reason}", is_error=True
                )
        except ImportError:
            logger.error("security.hooks not available — blocking all bash commands")
            return ToolResultBlock(
                content="Security: bash commands disabled (security module unavailable)",
                is_error=True,
            )
        except Exception as exc:
            logger.warning("Bash security check failed: %s", exc)
            return ToolResultBlock(
                content=f"Security validation error: {exc}", is_error=True
            )

        try:
            proc = await asyncio.create_subprocess_shell(
                command,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
                cwd=str(self._working_dir),
            )
            stdout, stderr = await asyncio.wait_for(
                proc.communicate(), timeout=float(timeout)
            )
        except asyncio.TimeoutError:
            return ToolResultBlock(
                content=f"Command timed out after {timeout}s: {command}",
                is_error=True,
            )

        output_parts = []
        if stdout:
            output_parts.append(stdout.decode("utf-8", errors="replace"))
        if stderr:
            output_parts.append(f"[stderr]\n{stderr.decode('utf-8', errors='replace')}")

        output = "\n".join(output_parts) or "(no output)"

        if proc.returncode != 0:
            return ToolResultBlock(
                content=f"Exit code {proc.returncode}\n{output}",
                is_error=True,
            )

        return ToolResultBlock(content=output)

    async def _exec_glob(self, tool_input: dict) -> ToolResultBlock:
        """Find files matching a glob pattern."""
        pattern = tool_input["pattern"]
        search_dir = tool_input.get("path")

        if search_dir:
            resolved, error = self._validate_path(search_dir)
            if error:
                return ToolResultBlock(content=error, is_error=True)
            base = resolved
        else:
            base = self._working_dir

        if not base.is_dir():
            return ToolResultBlock(
                content=f"Directory not found: {base}", is_error=True
            )

        full_pattern = str(base / pattern)
        matches = await asyncio.to_thread(
            glob_module.glob, full_pattern, recursive=True
        )

        # Sort and cap results
        matches.sort()
        total = len(matches)
        matches = matches[:_MAX_GLOB_RESULTS]

        if not matches:
            return ToolResultBlock(content=f"No files match pattern: {pattern}")

        # Show paths relative to working dir for readability
        relative = []
        for m in matches:
            try:
                relative.append(str(Path(m).relative_to(self._working_dir)))
            except ValueError:
                relative.append(m)

        result = "\n".join(relative)
        if total > _MAX_GLOB_RESULTS:
            result += f"\n\n... and {total - _MAX_GLOB_RESULTS} more (capped at {_MAX_GLOB_RESULTS})"

        return ToolResultBlock(content=result)

    async def _exec_grep(self, tool_input: dict) -> ToolResultBlock:
        """Search file contents using regex."""
        pattern = tool_input["pattern"]
        search_path = tool_input.get("path")
        glob_filter = tool_input.get("glob")

        if search_path:
            resolved, error = self._validate_path(search_path)
            if error:
                return ToolResultBlock(content=error, is_error=True)
            target = str(resolved)
        else:
            target = str(self._working_dir)

        # Prefer ripgrep if available, else grep
        rg_path = shutil.which("rg")

        if rg_path:
            cmd = [rg_path, "-n", "--max-count", "100", "--no-heading"]
            if glob_filter:
                cmd.extend(["--glob", glob_filter])
            cmd.extend([pattern, target])
        else:
            cmd = ["grep", "-rn", "--max-count=100"]
            if glob_filter:
                cmd.extend(["--include", glob_filter])
            cmd.extend([pattern, target])

        try:
            proc = await asyncio.create_subprocess_exec(
                *cmd,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
                cwd=str(self._working_dir),
            )
            stdout, stderr = await asyncio.wait_for(
                proc.communicate(), timeout=30.0
            )
        except asyncio.TimeoutError:
            return ToolResultBlock(
                content=f"Grep timed out searching for: {pattern}",
                is_error=True,
            )
        except FileNotFoundError:
            return ToolResultBlock(
                content="Neither 'rg' nor 'grep' found on system.",
                is_error=True,
            )

        output = stdout.decode("utf-8", errors="replace").strip()

        if not output:
            return ToolResultBlock(content=f"No matches found for: {pattern}")

        # Cap output lines
        lines = output.splitlines()
        total = len(lines)
        if total > _MAX_GREP_RESULTS:
            lines = lines[:_MAX_GREP_RESULTS]
            lines.append(
                f"\n... {total - _MAX_GREP_RESULTS} more matches (capped at {_MAX_GREP_RESULTS})"
            )

        return ToolResultBlock(content="\n".join(lines))

    # ------------------------------------------------------------------
    # WebFetch — read external docs without shell network calls
    # ------------------------------------------------------------------

    async def _exec_web_fetch(self, tool_input: dict) -> ToolResultBlock:
        """Fetch a URL and return plain text (HTML converted)."""
        url = str(tool_input["url"]).strip()

        parsed = urlparse(url)
        if parsed.scheme not in ("http", "https"):
            return ToolResultBlock(
                content=f"Error: only http/https URLs are supported, got '{url}'",
                is_error=True,
            )

        def _do_fetch() -> tuple[bytes, str]:
            req = Request(
                url,
                headers={
                    "User-Agent": "Mozilla/5.0 (compatible; OpenMagic AI/1.0)",
                    "Accept": "text/html,application/xhtml+xml,text/plain,*/*;q=0.8",
                },
            )
            with urlopen(req, timeout=_WEB_FETCH_TIMEOUT) as resp:
                content_type = resp.headers.get("Content-Type", "")
                data = resp.read(_MAX_WEB_FETCH_BYTES)
                return data, content_type

        try:
            data, content_type = await asyncio.wait_for(
                asyncio.to_thread(_do_fetch), timeout=_WEB_FETCH_TIMEOUT + 5
            )
        except Exception as exc:
            return ToolResultBlock(
                content=f"Error fetching {url}: {exc}", is_error=True
            )

        charset = "utf-8"
        match = re_module.search(r"charset=([\w-]+)", content_type)
        if match:
            charset = match.group(1)
        raw_text = data.decode(charset, errors="replace")

        if "html" in content_type.lower() or raw_text.lstrip().startswith(("<", "<!")):
            extractor = _TextExtractor()
            try:
                extractor.feed(raw_text)
            except Exception:
                pass  # keep whatever was extracted before the parse error
            text = extractor.text()
        else:
            text = re_module.sub(r"\n{3,}", "\n\n", raw_text).strip()

        if len(text) > _MAX_WEB_FETCH_CHARS:
            text = (
                text[:_MAX_WEB_FETCH_CHARS]
                + f"\n\n[Truncated: {len(text):,} chars total, showing "
                f"{_MAX_WEB_FETCH_CHARS:,}.]"
            )
        if not text:
            return ToolResultBlock(
                content=f"Fetched {url} but got no readable text content.",
                is_error=True,
            )
        return ToolResultBlock(content=f"# {url}\n\n{text}")

    # ------------------------------------------------------------------
    # Build-state bridges (implementation_plan.json / spec memory)
    #
    # Logic mirrors agents/tools_pkg/tools/{subtask,progress,memory}.py;
    # those use the Claude SDK @tool decorator, these are plain handlers
    # for the local ToolExecutor (OpenAI-compatible / Ollama path).
    # ------------------------------------------------------------------

    def _plan_file(self) -> Path | None:
        return self._spec_dir / "implementation_plan.json" if self._spec_dir else None

    async def _exec_update_subtask_status(self, tool_input: dict) -> ToolResultBlock:
        """Update subtask status in implementation_plan.json."""
        plan_file = self._plan_file()
        if plan_file is None:
            return ToolResultBlock(
                content="Error: spec directory not configured for this session; "
                "subtask status tracking is unavailable.",
                is_error=True,
            )

        subtask_id = str(tool_input["subtask_id"])
        status = str(tool_input["status"])
        notes = tool_input.get("notes", "")

        valid_statuses = ["pending", "in_progress", "completed", "failed"]
        if status not in valid_statuses:
            return ToolResultBlock(
                content=f"Error: Invalid status '{status}'. Must be one of: {valid_statuses}",
                is_error=True,
            )
        if not plan_file.exists():
            return ToolResultBlock(
                content="Error: implementation_plan.json not found", is_error=True
            )

        def _update() -> str | None:
            plan = json.loads(plan_file.read_text(encoding="utf-8"))
            found = False
            for phase in plan.get("phases", []):
                for subtask in phase.get("subtasks", []):
                    if subtask.get("id") == subtask_id:
                        subtask["status"] = status
                        if notes:
                            subtask["notes"] = str(notes)
                        subtask["updated_at"] = datetime.now(timezone.utc).isoformat()
                        found = True
                        break
                if found:
                    break
            if not found:
                return f"Error: Subtask '{subtask_id}' not found in implementation plan"
            plan["last_updated"] = datetime.now(timezone.utc).isoformat()
            plan_file.write_text(json.dumps(plan, indent=2), encoding="utf-8")
            return None

        try:
            error = await asyncio.to_thread(_update)
        except json.JSONDecodeError as exc:
            return ToolResultBlock(
                content=f"Error: Invalid JSON in implementation_plan.json: {exc}",
                is_error=True,
            )
        if error:
            return ToolResultBlock(content=error, is_error=True)
        return ToolResultBlock(
            content=f"Successfully updated subtask '{subtask_id}' to status '{status}'"
        )

    async def _exec_get_build_progress(self, tool_input: dict) -> ToolResultBlock:
        """Summarise subtask progress from implementation_plan.json."""
        plan_file = self._plan_file()
        if plan_file is None:
            return ToolResultBlock(
                content="Error: spec directory not configured for this session; "
                "build progress tracking is unavailable.",
                is_error=True,
            )
        if not plan_file.exists():
            return ToolResultBlock(
                content="No implementation plan found. Run the planner first.",
                is_error=True,
            )

        def _progress() -> str:
            plan = json.loads(plan_file.read_text(encoding="utf-8"))
            stats = {"total": 0, "completed": 0, "in_progress": 0, "pending": 0, "failed": 0}
            phases_summary: list[str] = []
            next_subtask: dict | None = None

            for phase in plan.get("phases", []):
                phase_id = phase.get("id") or phase.get("phase")
                phase_name = phase.get("name", phase_id)
                phase_subtasks = phase.get("subtasks", [])
                phase_completed = 0
                for subtask in phase_subtasks:
                    stats["total"] += 1
                    st = subtask.get("status", "pending")
                    if st == "completed":
                        stats["completed"] += 1
                        phase_completed += 1
                    elif st == "in_progress":
                        stats["in_progress"] += 1
                    elif st == "failed":
                        stats["failed"] += 1
                    else:
                        stats["pending"] += 1
                        if next_subtask is None:
                            next_subtask = {
                                "id": subtask.get("id"),
                                "description": subtask.get("description"),
                                "phase": phase_name,
                            }
                phases_summary.append(
                    f"  {phase_name}: {phase_completed}/{len(phase_subtasks)}"
                )

            pct = (stats["completed"] / stats["total"] * 100) if stats["total"] else 0
            result = (
                f"Build Progress: {stats['completed']}/{stats['total']} subtasks ({pct:.0f}%)\n\n"
                "Status breakdown:\n"
                f"  Completed: {stats['completed']}\n"
                f"  In Progress: {stats['in_progress']}\n"
                f"  Pending: {stats['pending']}\n"
                f"  Failed: {stats['failed']}\n\n"
                "Phases:\n" + "\n".join(phases_summary)
            )
            if next_subtask:
                result += (
                    "\n\nNext subtask to work on:\n"
                    f"  ID: {next_subtask['id']}\n"
                    f"  Phase: {next_subtask['phase']}\n"
                    f"  Description: {next_subtask['description']}"
                )
            elif stats["completed"] == stats["total"]:
                result += "\n\nAll subtasks completed! Build is ready for QA."
            return result

        try:
            result = await asyncio.to_thread(_progress)
        except Exception as exc:
            return ToolResultBlock(
                content=f"Error reading build progress: {exc}", is_error=True
            )
        return ToolResultBlock(content=result)

    async def _exec_record_gotcha(self, tool_input: dict) -> ToolResultBlock:
        """Append a gotcha to spec memory/gotchas.md."""
        if self._spec_dir is None:
            return ToolResultBlock(
                content="Error: spec directory not configured for this session.",
                is_error=True,
            )
        gotcha = str(tool_input["gotcha"])
        context = str(tool_input.get("context", ""))

        def _record() -> None:
            memory_dir = self._spec_dir / "memory"  # type: ignore[operator]
            memory_dir.mkdir(parents=True, exist_ok=True)
            gotchas_file = memory_dir / "gotchas.md"
            timestamp = datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M")
            entry = f"\n## [{timestamp}]\n{gotcha}"
            if context:
                entry += f"\n\n_Context: {context}_"
            entry += "\n"
            is_new = not gotchas_file.exists()
            with open(gotchas_file, "a", encoding="utf-8") as f:
                if is_new:
                    f.write(
                        "# Gotchas & Pitfalls\n\n"
                        "Things to watch out for in this codebase.\n"
                    )
                f.write(entry)

        try:
            await asyncio.to_thread(_record)
        except Exception as exc:
            return ToolResultBlock(
                content=f"Error recording gotcha: {exc}", is_error=True
            )
        return ToolResultBlock(content=f"Recorded gotcha: {gotcha}")

    async def _exec_record_discovery(self, tool_input: dict) -> ToolResultBlock:
        """Upsert a discovery into spec memory/codebase_map.json."""
        if self._spec_dir is None:
            return ToolResultBlock(
                content="Error: spec directory not configured for this session.",
                is_error=True,
            )
        file_path = str(tool_input["file_path"])
        description = str(tool_input["description"])
        category = str(tool_input.get("category", "general"))

        def _record() -> None:
            memory_dir = self._spec_dir / "memory"  # type: ignore[operator]
            memory_dir.mkdir(parents=True, exist_ok=True)
            map_file = memory_dir / "codebase_map.json"
            if map_file.exists():
                codebase_map = json.loads(map_file.read_text(encoding="utf-8"))
            else:
                codebase_map = {"discovered_files": {}, "last_updated": None}
            now = datetime.now(timezone.utc).isoformat()
            codebase_map.setdefault("discovered_files", {})[file_path] = {
                "description": description,
                "category": category,
                "discovered_at": now,
            }
            codebase_map["last_updated"] = now
            map_file.write_text(json.dumps(codebase_map, indent=2), encoding="utf-8")

        try:
            await asyncio.to_thread(_record)
        except Exception as exc:
            return ToolResultBlock(
                content=f"Error recording discovery: {exc}", is_error=True
            )
        return ToolResultBlock(
            content=f"Recorded discovery for '{file_path}': {description}"
        )


__all__ = ["ToolExecutor"]
