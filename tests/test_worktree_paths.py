#!/usr/bin/env python3
"""
Tests for cross-platform worktree path parsing
==============================================

Covers ``extract_spec_name_from_worktree_path`` in
``server/routes/projects.py`` — the parser used by the
``GET /{project_id}/worktrees`` endpoint to filter the output of
``git worktree list --porcelain``.

Bug (P1-A): the original regex ``r'/\\.openmagic-ai/worktrees/tasks/([^/]+)$'``
only matched POSIX separators. On Windows git prints backslash paths
(``G:\\proj\\.openmagic-ai\\worktrees\\tasks\\001-x``), so the regex never
matched and every worktree silently disappeared from the UI.

The fix normalizes separators to ``/`` before matching, so both styles
(and mixed ones) work while POSIX behaviour is unchanged.
"""

import sys
from pathlib import Path

# Add web-server to path so we can import server modules
# (same pattern as tests/test_tty_compat.py)
sys.path.insert(0, str(Path(__file__).parent.parent / "apps" / "web-server"))

from server.routes.projects import (  # noqa: E402
    extract_spec_name_from_worktree_path,
)


class TestExtractSpecNameFromWorktreePath:
    """Path parsing must accept POSIX, Windows and mixed separators."""

    def test_posix_path_matches(self):
        wt_path = "/home/user/project/.openmagic-ai/worktrees/tasks/001-feature"
        assert extract_spec_name_from_worktree_path(wt_path) == "001-feature"

    def test_posix_path_with_digits_and_dashes(self):
        wt_path = "/srv/repos/proj/.openmagic-ai/worktrees/tasks/042-fix-bug-123"
        assert extract_spec_name_from_worktree_path(wt_path) == "042-fix-bug-123"

    def test_windows_path_matches(self):
        # What `git worktree list --porcelain` prints on Windows
        wt_path = r"G:\project\OpenMagic AI\.openmagic-ai\worktrees\tasks\001-x"
        assert extract_spec_name_from_worktree_path(wt_path) == "001-x"

    def test_windows_path_matches_drive_root(self):
        wt_path = r"C:\repo\.openmagic-ai\worktrees\tasks\spec-name"
        assert extract_spec_name_from_worktree_path(wt_path) == "spec-name"

    def test_mixed_separators_match(self):
        wt_path = "G:/project/proj\\.openmagic-ai\\worktrees/tasks/007-mixed"
        assert extract_spec_name_from_worktree_path(wt_path) == "007-mixed"

    def test_unrelated_path_does_not_match(self):
        wt_path = "/home/user/other-project/worktrees/tasks/001-feature"
        assert extract_spec_name_from_worktree_path(wt_path) is None

    def test_plain_repo_path_does_not_match(self):
        wt_path = "/home/user/project"
        assert extract_spec_name_from_worktree_path(wt_path) is None

    def test_empty_path_does_not_match(self):
        assert extract_spec_name_from_worktree_path("") is None

    def test_dot_openmagic_ai_but_not_worktrees_tasks_does_not_match(self):
        wt_path = "/home/user/project/.openmagic-ai/specs/001-feature"
        assert extract_spec_name_from_worktree_path(wt_path) is None

    def test_dot_openmagic_ai_worktrees_tasks_in_the_middle_does_not_match(self):
        # The spec name anchor is end-of-string: nested paths must not match
        wt_path = (
            "/home/user/project/.openmagic-ai/worktrees/tasks/001-feature"
            "/.openmagic-ai/specs/001-feature"
        )
        assert extract_spec_name_from_worktree_path(wt_path) is None

    def test_partial_suffix_does_not_match(self):
        # ".../tasks/" prefix must follow .openmagic-ai/worktrees exactly,
        # and a trailing slash means the segment is empty -> no match
        wt_path = "/home/user/project/.openmagic-ai/worktrees/tasks/"
        assert extract_spec_name_from_worktree_path(wt_path) is None
