"""
ToolRepeatGuard — loop breaker for repeated failing tool calls
==============================================================

Local models (Strata/Qwen via the OpenAI-compatible agentic providers)
sometimes emit malformed ``tool_calls`` where the arguments are fragments
of the model's own prose instead of a real command (e.g. ``notes``,
``baseline``).  The security allowlist correctly rejects them, but the
model keeps re-issuing the *same* broken call turn after turn — one real
005 session burned 174 identical failing ``Bash`` calls before hitting
max_turns.

``ToolRepeatGuard`` tracks per-(tool name, args) failure counts inside
the agentic loop:

* first ``threshold - 1`` failures pass through untouched;
* the ``threshold``-th failure gets a corrective warning appended to the
  tool result telling the model to stop retrying that exact call;
* any further occurrence of the same call halts the session instead of
  executing it (``should_halt``), so the loop can never spin forever.

A successful call with the same key resets its counter — only *repeated
failing* calls trigger the guard.

Threshold resolution: explicit constructor arg → ``AGENTIC_REPEAT_GUARD_THRESHOLD``
env var → default 5.
"""

from __future__ import annotations

import json
import logging
import os

logger = logging.getLogger(__name__)

_DEFAULT_THRESHOLD: int = 5
_THRESHOLD_ENV: str = "AGENTIC_REPEAT_GUARD_THRESHOLD"

# Appended to the tool result when the guard fires for the first time.
# ``{threshold}`` is formatted by the caller.
CORRECTIVE_SUFFIX_TEMPLATE = (
    "\n\n[REPEAT GUARD] This exact tool call has now failed {threshold} "
    "time(s) in a row. Do NOT retry it. Choose a different approach, or "
    "finish with a plain-text summary of what you could not do."
)


def resolve_repeat_guard_threshold() -> int:
    """Resolve the repeat-guard threshold: env var override, then default."""
    raw = os.environ.get(_THRESHOLD_ENV, "").strip()
    if raw:
        try:
            value = int(raw)
            if value > 0:
                return value
            logger.warning(
                "%s=%d is not positive; using default %d",
                _THRESHOLD_ENV,
                value,
                _DEFAULT_THRESHOLD,
            )
        except ValueError:
            logger.warning(
                "%s=%r is not an integer; using default %d",
                _THRESHOLD_ENV,
                raw,
                _DEFAULT_THRESHOLD,
            )
    return _DEFAULT_THRESHOLD


class ToolRepeatGuard:
    """Counts consecutive failures per identical tool call.

    Usage inside an agentic loop::

        guard = ToolRepeatGuard()
        ...
        key = ToolRepeatGuard.key_for(name, args)
        if guard.should_halt(key):
            # stop the session — the model ignored the corrective warning
            ...
        result = await executor.execute(name, args)
        if result.is_error:
            if guard.note_failure(key):
                # threshold reached: append CORRECTIVE_SUFFIX_TEMPLATE
                ...
        else:
            guard.note_success(key)
    """

    def __init__(self, threshold: int | None = None) -> None:
        if threshold is None:
            threshold = resolve_repeat_guard_threshold()
        self.threshold = max(1, int(threshold))
        self._failures: dict[tuple[str, str], int] = {}

    @staticmethod
    def key_for(tool_name: str, tool_args: dict) -> tuple[str, str]:
        """Canonical key for a tool call: name + stable args serialization."""
        try:
            args_json = json.dumps(
                tool_args, sort_keys=True, default=str, ensure_ascii=False
            )
        except (TypeError, ValueError):
            args_json = repr(tool_args)
        return (tool_name or "", args_json)

    def should_halt(self, key: tuple[str, str]) -> bool:
        """True once the threshold was reached (corrective already issued).

        The caller must NOT execute the call anymore and should end the
        session instead.
        """
        return self._failures.get(key, 0) >= self.threshold

    def note_failure(self, key: tuple[str, str]) -> bool:
        """Record a failed call. Returns True when the threshold is hit.

        ``True`` means the caller should append the corrective warning to
        the tool result so the model gets one chance to change course.
        """
        self._failures[key] = self._failures.get(key, 0) + 1
        return self._failures[key] == self.threshold

    def note_success(self, key: tuple[str, str]) -> None:
        """Reset the counter for a call that succeeded."""
        self._failures.pop(key, None)
