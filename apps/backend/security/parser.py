"""
Command Parsing Utilities
==========================

Functions for parsing and extracting commands from shell command strings.
Handles compound commands, pipes, subshells, and various shell constructs.
"""

import os
import re
import shlex


# A heredoc introducer plus its body, up to the closing delimiter line:
#   << 'EOF' ... body ... EOF      (also <<<, <<-, quoted delimiters)
# The body is data (fed to cat and friends), not commands.  But shlex
# tokenizes it as ordinary words, and a '|' or '&&' inside a markdown
# table or code sample in the body is then mistaken for a command
# separator - leaking body words (e.g. "NOT", table headers) into the
# extracted command list where they get blocked as bogus commands.
_HEREDOC_RE = re.compile(
    r"<<-?\s*([\"']?)([A-Za-z_][A-Za-z0-9_]*)\1"  # introducer (quoting remembered)
    r"[^\n]*\n"                                    # rest of the introducer line
    r"(?:.*\n)*?"                                  # body lines (non-greedy)
    r"[ \t]*\2[ \t]*(?=\n|$)"                      # closing delimiter line
)


def strip_heredoc_bodies(command_string: str) -> str:
    """Remove heredoc bodies so their contents are not tokenized as commands."""
    return _HEREDOC_RE.sub("", command_string)


def _logical_lines(command_string: str) -> list[str]:
    """Split a command string into logical lines.

    A newline outside quotes ends a command sequence (each line starts a
    fresh command), while newlines inside quotes or after a backslash
    continuation keep the sequence together.  Needed because heredoc
    stripping can leave commands on separate lines with no operator
    between them.
    """
    lines: list[str] = []
    cur: list[str] = []
    in_single = False
    in_double = False
    escape = False
    for ch in command_string:
        if escape:
            cur.append(ch)
            escape = False
            continue
        if ch == "\\" and not in_single:
            cur.append(ch)
            escape = True
            continue
        if ch == "'" and not in_double:
            in_single = not in_single
        elif ch == '"' and not in_single:
            in_double = not in_double
        if ch == "\n" and not in_single and not in_double:
            lines.append("".join(cur))
            cur = []
            continue
        cur.append(ch)
    lines.append("".join(cur))
    return [line.strip() for line in lines if line.strip()]


def split_command_segments(command_string: str) -> list[str]:
    """
    Split a compound command into individual command segments.

    Handles command chaining (&&, ||, ;) but not pipes (those are single commands).
    """
    # Split on && and || while preserving the ability to handle each segment
    segments = re.split(r"\s*(?:&&|\|\|)\s*", command_string)

    # Further split on semicolons
    result = []
    for segment in segments:
        sub_segments = re.split(r'(?<!["\'])\s*;\s*(?!["\'])', segment)
        for sub in sub_segments:
            sub = sub.strip()
            if sub:
                result.append(sub)

    return result


def _split_unquoted_semicolons(command_string: str) -> list[str]:
    """Split on ';' characters that are outside quotes.

    The old regex approach (lookbehind on the preceding char) split on
    semicolons *inside* double quotes too - e.g. the ';' in
    ``python3 -c "import json; print(...)"`` - producing a bogus segment
    whose leading word then got blocked as an unknown command.
    """
    parts: list[str] = []
    cur: list[str] = []
    in_single = False
    in_double = False
    escape = False
    for ch in command_string:
        if escape:
            cur.append(ch)
            escape = False
            continue
        if ch == "\\" and not in_single:
            cur.append(ch)
            escape = True
            continue
        if ch == "'" and not in_double:
            in_single = not in_single
        elif ch == '"' and not in_single:
            in_double = not in_double
        if ch == ";" and not in_single and not in_double:
            parts.append("".join(cur))
            cur = []
            continue
        cur.append(ch)
    parts.append("".join(cur))
    return [part.strip() for part in parts if part.strip()]


def extract_commands(command_string: str) -> list[str]:
    """
    Extract command names from a shell command string.

    Handles pipes, command chaining (&&, ||, ;), and subshells.
    Returns the base command names (without paths).
    """
    commands = []

    # Drop heredoc bodies first - they are data, not commands.
    command_string = strip_heredoc_bodies(command_string)

    # Split into logical lines (newline outside quotes = new command
    # sequence), then on semicolons that aren't inside quotes
    segments: list[str] = []
    for line in _logical_lines(command_string):
        segments.extend(_split_unquoted_semicolons(line))

    for segment in segments:
        segment = segment.strip()
        if not segment:
            continue

        try:
            tokens = shlex.split(segment)
        except ValueError:
            # Complex quoting (heredocs, command substitution) — can't tokenize fully.
            # Fallback: extract leading command name from the raw segment.
            match = re.match(r'^\s*(?:\w+=\S*\s+)*(\S+)', segment)
            if match:
                cmd = os.path.basename(match.group(1))
                if cmd and not cmd.startswith('-'):
                    commands.append(cmd)
            continue

        if not tokens:
            continue

        # Track when we expect a command vs arguments
        expect_command = True

        for token in tokens:
            # Shell operators indicate a new command follows
            if token in ("|", "||", "&&", "&"):
                expect_command = True
                continue

            # Skip shell keywords that precede commands
            if token in (
                "if",
                "then",
                "else",
                "elif",
                "fi",
                "for",
                "while",
                "until",
                "do",
                "done",
                "case",
                "esac",
                "in",
                "!",
                "{",
                "}",
                "(",
                ")",
                "function",
            ):
                continue

            # Skip flags/options
            if token.startswith("-"):
                continue

            # Skip variable assignments (VAR=value)
            if "=" in token and not token.startswith("="):
                continue

            # Skip here-doc markers
            if token in ("<<", "<<<", ">>", ">", "<", "2>", "2>&1", "&>"):
                continue

            if expect_command:
                # Extract the base command name (handle paths like /usr/bin/python)
                cmd = os.path.basename(token)
                commands.append(cmd)
                expect_command = False

    return commands


def get_command_for_validation(cmd: str, segments: list[str]) -> str:
    """
    Find the specific command segment that contains the given command.
    """
    for segment in segments:
        segment_commands = extract_commands(segment)
        if cmd in segment_commands:
            return segment
    return ""
