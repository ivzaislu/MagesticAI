"""
Review State Management
=======================

Handles the persistence and validation of review approval state for specs.
Tracks approval status, feedback, and detects changes to specs after approval.
"""

import hashlib
import json
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path

# State file name
REVIEW_STATE_FILE = "review_state.json"


def _compute_file_hash(file_path: Path) -> str:
    """Compute MD5 hash of a file's contents for change detection."""
    if not file_path.exists():
        return ""
    try:
        content = file_path.read_text(encoding="utf-8")
        return hashlib.md5(content.encode("utf-8"), usedforsecurity=False).hexdigest()
    except (OSError, UnicodeDecodeError):
        return ""


# Whitelists of structural fields that define the approved scope of the
# plan. Everything else is runtime tracking: statuses, blockers, notes,
# actual/expected outputs, timestamps, session ids, QA signoff, progress
# — plus ANY unknown keys the agent may add while working (e.g. a "note"
# recorded on a completed subtask). A whitelist (rather than a blacklist
# of volatile keys) guarantees that build-progress churn can never
# invalidate the human approval and send run.py into a BUILD BLOCKED /
# re-approval loop; only genuine edits of the approved structure still
# require re-approval.
#
# The unions cover all plan layouts produced by the pipeline: the spec
# contract layout (feature/phases/chunks), the Subtask dataclass layout,
# the BMad story layout, and the current LLM-planner layout.
_PLAN_TOP_KEYS = frozenset(
    {
        "feature",
        "workflow_type",
        "task",
        "workflow",
        "mode",
        "constraints",
        "phases",
        "risks",
        "subtasks",
        "services_involved",
        "final_acceptance",
    }
)
_PHASE_KEYS = frozenset(
    {
        "phase",
        "id",
        "name",
        "goal",
        "type",
        "depends_on",
        "parallel_safe",
        "subtasks",
        "chunks",
    }
)
_SUBTASK_KEYS = frozenset(
    {
        "id",
        "title",
        "description",
        "user_story",
        "acceptance",
        "acceptance_criteria",
        "files",
        "files_to_modify",
        "files_to_create",
        "patterns_from",
        "verification",
        "expected_output",
        "depends_on",
        "service",
        "all_services",
        "story_points",
        "priority",
        "technical_context",
        "technical_notes",
        "architecture_references",
    }
)


def _normalize_plan_for_hash(data: object) -> object:
    """Keep only structural fields of a parsed implementation plan.

    Keeps the approved scope (task description, phases, subtask ids,
    titles, descriptions, file lists, acceptance criteria, dependencies)
    so genuine plan edits still require re-approval, while dropping all
    runtime tracking fields — including unknown keys added by the agent.
    """
    if not isinstance(data, dict):
        return data

    normalized = {k: v for k, v in data.items() if k in _PLAN_TOP_KEYS}

    def _clean_subtask(st: object) -> object:
        if isinstance(st, dict):
            return {k: v for k, v in st.items() if k in _SUBTASK_KEYS}
        return st

    phases = normalized.get("phases")
    if isinstance(phases, list):
        new_phases = []
        for phase in phases:
            if isinstance(phase, dict):
                phase = {k: v for k, v in phase.items() if k in _PHASE_KEYS}
                # Both layouts carry the list: 'subtasks' (current) and
                # 'chunks' (spec-contract/legacy alias)
                for list_key in ("subtasks", "chunks"):
                    if isinstance(phase.get(list_key), list):
                        phase[list_key] = [
                            _clean_subtask(st) for st in phase[list_key]
                        ]
            new_phases.append(phase)
        normalized["phases"] = new_phases

    # Older plan layouts may use a flat subtasks list
    if isinstance(normalized.get("subtasks"), list):
        normalized["subtasks"] = [
            _clean_subtask(st) for st in normalized["subtasks"]
        ]

    return normalized


def _compute_plan_hash(plan_file: Path) -> str:
    """Hash implementation_plan.json ignoring runtime-volatile fields.

    Falls back to a raw file hash if the plan cannot be parsed as JSON.
    """
    if not plan_file.exists():
        return ""
    try:
        plan_data = json.loads(plan_file.read_text(encoding="utf-8"))
        normalized = json.dumps(
            _normalize_plan_for_hash(plan_data),
            sort_keys=True,
            ensure_ascii=False,
        )
        return hashlib.md5(
            normalized.encode("utf-8"), usedforsecurity=False
        ).hexdigest()
    except (OSError, UnicodeDecodeError, json.JSONDecodeError):
        return _compute_file_hash(plan_file)


def _compute_spec_hash(spec_dir: Path) -> str:
    """
    Compute a combined hash of spec.md and implementation_plan.json.
    Used to detect changes after approval.

    The plan portion ignores runtime-volatile fields (subtask statuses,
    plan status, qa_signoff) because the build pipeline rewrites them as
    it progresses; only structural changes should require re-approval.
    """
    spec_hash = _compute_file_hash(spec_dir / "spec.md")
    plan_hash = _compute_plan_hash(spec_dir / "implementation_plan.json")
    combined = f"{spec_hash}:{plan_hash}"
    return hashlib.md5(combined.encode("utf-8"), usedforsecurity=False).hexdigest()


def _compute_legacy_spec_hash(spec_dir: Path) -> str:
    """Pre-normalization hash (raw file bytes), kept for approval migration.

    Approvals stored before volatile-field normalization were hashed with
    raw file contents. Accepting the legacy hash as well lets existing
    approvals survive the algorithm change when nothing actually changed.
    """
    spec_hash = _compute_file_hash(spec_dir / "spec.md")
    plan_hash = _compute_file_hash(spec_dir / "implementation_plan.json")
    combined = f"{spec_hash}:{plan_hash}"
    return hashlib.md5(combined.encode("utf-8"), usedforsecurity=False).hexdigest()


@dataclass
class ReviewState:
    """
    Tracks human review status for a spec.

    Attributes:
        approved: Whether the spec has been approved for build
        approved_by: Who approved (username or 'auto' for --auto-approve)
        approved_at: ISO timestamp of approval
        feedback: List of feedback comments from review sessions
        spec_hash: Hash of spec files at time of approval (for change detection)
        review_count: Number of review sessions conducted
    """

    approved: bool = False
    approved_by: str = ""
    approved_at: str = ""
    feedback: list[str] = field(default_factory=list)
    spec_hash: str = ""
    review_count: int = 0

    def to_dict(self) -> dict:
        """Convert to dictionary for JSON serialization."""
        return {
            "approved": self.approved,
            "approved_by": self.approved_by,
            "approved_at": self.approved_at,
            "feedback": self.feedback,
            "spec_hash": self.spec_hash,
            "review_count": self.review_count,
        }

    @classmethod
    def from_dict(cls, data: dict) -> "ReviewState":
        """Create from dictionary."""
        return cls(
            approved=data.get("approved", False),
            approved_by=data.get("approved_by", ""),
            approved_at=data.get("approved_at", ""),
            feedback=data.get("feedback", []),
            spec_hash=data.get("spec_hash", ""),
            review_count=data.get("review_count", 0),
        )

    def save(self, spec_dir: Path) -> None:
        """Save state to the spec directory."""
        state_file = Path(spec_dir) / REVIEW_STATE_FILE
        with open(state_file, "w") as f:
            json.dump(self.to_dict(), f, indent=2)

    @classmethod
    def load(cls, spec_dir: Path) -> "ReviewState":
        """
        Load state from the spec directory.

        Returns a new empty ReviewState if file doesn't exist or is invalid.
        """
        state_file = Path(spec_dir) / REVIEW_STATE_FILE
        if not state_file.exists():
            return cls()

        try:
            with open(state_file) as f:
                return cls.from_dict(json.load(f))
        except (OSError, json.JSONDecodeError):
            return cls()

    def is_approved(self) -> bool:
        """Check if the spec is approved (simple check)."""
        return self.approved

    def is_approval_valid(self, spec_dir: Path) -> bool:
        """
        Check if the approval is still valid (spec hasn't changed).

        Returns False if:
        - Not approved
        - spec.md or implementation_plan.json changed since approval
        """
        if not self.approved:
            return False

        if not self.spec_hash:
            # Legacy approval without hash - treat as valid
            return True

        current_hash = _compute_spec_hash(spec_dir)
        if self.spec_hash == current_hash:
            return True

        # Migration: approvals stored before volatile-field normalization
        # were hashed with the legacy (raw bytes) algorithm. Accept a legacy
        # match so approvals whose files never changed survive the change.
        return self.spec_hash == _compute_legacy_spec_hash(spec_dir)

    def approve(
        self,
        spec_dir: Path,
        approved_by: str = "user",
        auto_save: bool = True,
    ) -> None:
        """
        Mark the spec as approved and compute the current hash.

        Args:
            spec_dir: Spec directory path
            approved_by: Who is approving ('user', 'auto', or username)
            auto_save: Whether to automatically save after approval
        """
        self.approved = True
        self.approved_by = approved_by
        self.approved_at = datetime.now().isoformat()
        self.spec_hash = _compute_spec_hash(spec_dir)
        self.review_count += 1

        if auto_save:
            self.save(spec_dir)

    def reject(self, spec_dir: Path, auto_save: bool = True) -> None:
        """
        Mark the spec as not approved.

        Args:
            spec_dir: Spec directory path
            auto_save: Whether to automatically save after rejection
        """
        self.approved = False
        self.approved_by = ""
        self.approved_at = ""
        self.spec_hash = ""
        self.review_count += 1

        if auto_save:
            self.save(spec_dir)

    def add_feedback(
        self,
        feedback: str,
        spec_dir: Path | None = None,
        auto_save: bool = True,
    ) -> None:
        """
        Add a feedback comment.

        Args:
            feedback: The feedback text to add
            spec_dir: Spec directory path (required if auto_save=True)
            auto_save: Whether to automatically save after adding feedback
        """
        timestamp = datetime.now().strftime("%Y-%m-%d %H:%M")
        self.feedback.append(f"[{timestamp}] {feedback}")

        if auto_save and spec_dir:
            self.save(spec_dir)

    def invalidate(self, spec_dir: Path, auto_save: bool = True) -> None:
        """
        Invalidate the current approval (e.g., when spec changes).

        Keeps the feedback history but clears approval status.

        Args:
            spec_dir: Spec directory path
            auto_save: Whether to automatically save
        """
        self.approved = False
        self.approved_at = ""
        self.spec_hash = ""
        # Keep approved_by and feedback as history

        if auto_save:
            self.save(spec_dir)


def get_review_status_summary(spec_dir: Path) -> dict:
    """
    Get a summary of the review status for display.

    Returns:
        Dictionary with status information
    """
    state = ReviewState.load(spec_dir)
    current_hash = _compute_spec_hash(spec_dir)

    return {
        "approved": state.approved,
        "valid": state.is_approval_valid(spec_dir),
        "approved_by": state.approved_by,
        "approved_at": state.approved_at,
        "review_count": state.review_count,
        "feedback_count": len(state.feedback),
        "spec_changed": state.spec_hash != current_hash if state.spec_hash else False,
    }
