"""
Issue reply service for the Ship flow (Issue -> PR -> Ship).

After a task is shipped, generate a short summary comment for the linked
GitHub issue: what was implemented, the PR link, and the current PR status.

The LLM call goes through the unified provider factory (OpenAI-first —
works with Strata and any OpenAI-compatible endpoint; Claude stays
optional).  If the LLM fails for any reason, a plain template comment is
used instead so Ship never breaks on a missing/unreachable model.
"""

import json
import logging
import sys
from pathlib import Path

logger = logging.getLogger(__name__)


def _backend_on_path() -> None:
    """Ensure apps/backend is importable (same pattern as other web-server code)."""
    backend_path = Path(__file__).resolve().parent.parent.parent.parent / "backend"
    if str(backend_path) not in sys.path:
        sys.path.insert(0, str(backend_path))


def _resolve_model() -> str:
    """Resolve the LLM model: Settings-UI defaultModel, else phase_config default."""
    settings_file = Path.home() / ".openmagic-ai" / "settings.json"
    if settings_file.exists():
        try:
            settings = json.loads(settings_file.read_text(encoding="utf-8"))
            model = (settings.get("defaultModel") or "").strip()
            if model:
                return model
        except (json.JSONDecodeError, OSError):
            pass
    _backend_on_path()
    from phase_config import DEFAULT_UTILITY_MODEL
    return DEFAULT_UTILITY_MODEL


def _build_context(spec_dir: Path) -> str:
    """Compact build facts for the reply prompt (subtasks + QA outcome)."""
    parts: list[str] = []

    plan_file = spec_dir / "implementation_plan.json"
    if plan_file.exists():
        try:
            plan = json.loads(plan_file.read_text(encoding="utf-8"))
            lines: list[str] = []
            for st in (plan.get("subtasks") or [])[:20]:
                if isinstance(st, dict):
                    desc = st.get("description") or st.get("title") or ""
                    status = st.get("status") or "unknown"
                    if desc:
                        lines.append(f"- [{status}] {desc}")
            if lines:
                parts.append("Subtasks:\n" + "\n".join(lines))
            qa_signoff = plan.get("qa_signoff") or {}
            if qa_signoff.get("status"):
                parts.append(f"QA signoff: {qa_signoff.get('status')}")
        except (json.JSONDecodeError, OSError) as e:
            logger.debug(f"Could not read implementation plan: {e}")

    qa_report = spec_dir / "qa_report.md"
    if qa_report.exists():
        try:
            parts.append("QA report (excerpt):\n" + qa_report.read_text(encoding="utf-8")[:1200])
        except OSError:
            pass

    return "\n\n".join(parts)[:3500] or "No build details available."


def _template_reply(issue_title: str, pr_url: str, pr_number: int | None) -> str:
    """Fallback comment when the LLM is unavailable — always succeeds."""
    if pr_url:
        pr_line = f"Pull request: {pr_url}"
    elif pr_number:
        pr_line = f"Pull request #{pr_number}"
    else:
        pr_line = "Work pushed to the task branch"
    return (
        f"Implemented: **{issue_title}**.\n\n"
        f"{pr_line}\n\n"
        "The PR is open and awaiting review and merge."
    )


async def generate_issue_reply(
    issue_title: str,
    issue_number: int,
    pr_url: str,
    pr_number: int | None,
    spec_dir: Path,
) -> str:
    """
    Generate the issue comment for a shipped task.

    Tries the configured LLM via the provider factory; falls back to a
    template on any failure so the Ship flow always produces a comment.
    """
    context = _build_context(spec_dir)

    prompt = (
        f"Write a GitHub issue comment for issue #{issue_number}: \"{issue_title}\"\n\n"
        f"An AI coding agent has implemented the fix. Build summary:\n{context}\n\n"
        f"Pull request: {pr_url}\n\n"
        "Rules:\n"
        "- Max 120 words.\n"
        "- Match the language of the issue title.\n"
        "- 1-3 bullets on what was implemented, then mention the pull request "
        "and that it is open and awaiting review/merge by the maintainer.\n"
        "- No greetings, no signatures, plain text or light markdown.\n"
    )

    try:
        _backend_on_path()
        from phase_config import infer_provider_from_model, get_provider_extra_kwargs
        from providers.factory import get_qa_llm_provider

        model = _resolve_model()
        provider_name = infer_provider_from_model(model)
        kwargs: dict = {"model": model}
        if provider_name in ("openai-compatible", "ollama"):
            # HTTP providers: endpoint/key resolved from llm_endpoints or env
            kwargs.update(get_provider_extra_kwargs(provider_name, model))
        else:
            # CLI-style providers (claude/codex/gemini) need a working directory
            # Project root = spec_dir(.openmagic-ai/specs/<id>) ^ 3
            kwargs["working_dir"] = spec_dir.parent.parent.parent
        provider = get_qa_llm_provider(provider_name, **kwargs)
        logger.info(f"Issue reply generation: provider={provider_name} model={model}")

        async with provider:
            await provider.query(prompt)
            parts: list[str] = []
            async for msg in provider.receive_response():
                for block in getattr(msg, "content", []):
                    text = getattr(block, "text", None)
                    if text:
                        parts.append(text)

        reply = "".join(parts).strip()
        if reply:
            return reply
        raise RuntimeError("Empty LLM response")
    except Exception as e:
        logger.warning(f"LLM issue reply failed, using template: {e}")
        return _template_reply(issue_title, pr_url, pr_number)
