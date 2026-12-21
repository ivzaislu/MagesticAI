"""
Utility LLM Client Factory
==========================

Factory for creating minimal clients for single-turn utility operations
like commit message generation, merge conflict resolution, and batch analysis.

Two backends are supported:

* ``claude-*`` / shorthand models -> minimal Claude Agent SDK client.
  Requires the OPTIONAL ``claude-agent-sdk`` package plus an OAuth token
  (install with ``pip install claude-agent-sdk``).
* Any other model (``openai:*``, ``openai-compatible:*``, ``ollama:*``,
  gpt-*/codex, gemini-*) -> a ``BaseLLMProvider`` from ``providers.factory``.
  No SDK needed; works against OpenAI API, LM Studio, vLLM, OpenRouter, etc.

Both backends return objects exposing the same interface used by callers:
async context manager + ``query()`` + ``receive_response()``, with messages
duck-typed by class name (``AssistantMessage`` / ``TextBlock``).

Example usage:
    from core.simple_client import create_simple_client

    # For commit message generation (text-only, no tools)
    client = create_simple_client(agent_type="commit_message")

    # For merge conflict resolution (text-only, no tools)
    client = create_simple_client(agent_type="merge_resolver")

    # For insights extraction
    client = create_simple_client(agent_type="insights", cwd=project_dir)
"""

from pathlib import Path
from typing import Any

from agents.tools_pkg import get_agent_config, get_default_thinking_level
from core.model_config import DEFAULT_UTILITY_MODEL
from phase_config import (
    get_provider_extra_kwargs,
    get_thinking_budget,
    infer_provider_from_model,
)


class _SystemPromptWrapper:
    """Wrap a BaseLLMProvider so a system prompt is prepended to queries.

    Keeps the ``async with client: client.query(...) / receive_response()``
    contract identical to ClaudeSDKClient for callers.
    """

    def __init__(self, provider: Any, system_prompt: str | None) -> None:
        self._provider = provider
        self._system_prompt = system_prompt

    def _compose(self, prompt: str) -> str:
        if self._system_prompt:
            return f"{self._system_prompt}\n\n{prompt}"
        return prompt

    async def __aenter__(self) -> "_SystemPromptWrapper":
        await self._provider.__aenter__()
        return self

    async def __aexit__(self, exc_type, exc_val, exc_tb) -> None:
        await self._provider.__aexit__(exc_type, exc_val, exc_tb)

    async def query(self, prompt: str) -> None:
        await self._provider.query(self._compose(prompt))

    def receive_response(self):
        return self._provider.receive_response()


def create_simple_client(
    agent_type: str = "merge_resolver",
    model: str = DEFAULT_UTILITY_MODEL,
    system_prompt: str | None = None,
    cwd: Path | None = None,
    max_turns: int = 1,
    max_thinking_tokens: int | None = None,
) -> Any:
    """
    Create a minimal client for single-turn utility operations.

    Routes to the Claude Agent SDK when the model is a Claude model (and the
    optional SDK is installed), otherwise to a lightweight
    ``BaseLLMProvider`` (OpenAI-compatible endpoints, Ollama, Codex, Gemini).

    Args:
        agent_type: Agent type from AGENT_CONFIGS. Determines available tools
                   on the Claude SDK path (the provider path is text-only).
                   Common utility types:
                   - "merge_resolver" - Text-only merge conflict analysis
                   - "commit_message" - Text-only commit message generation
                   - "insights" - Read-only code insight extraction
                   - "batch_analysis" - Read-only batch issue analysis
                   - "batch_validation" - Read-only validation
        model: Model ID to use (defaults to DEFAULT_UTILITY_MODEL; set
               UTILITY_MODEL_ID env var to override, e.g. "openai:gpt-4o-mini"
               or "claude-haiku-4-5-20251001")
        system_prompt: Optional custom system prompt (for specialized tasks)
        cwd: Working directory for file operations (optional)
        max_turns: Maximum conversation turns (SDK path only; default 1)
        max_thinking_tokens: Override thinking budget (SDK path only)

    Returns:
        ClaudeSDKClient (Claude path) or BaseLLMProvider-based client, both
        supporting ``async with`` + ``query()`` + ``receive_response()``.

    Raises:
        ValueError: If agent_type is not found in AGENT_CONFIGS (SDK path)
        ImportError: If a Claude model is requested without claude-agent-sdk
    """
    provider_name = infer_provider_from_model(model)

    if provider_name == "claude":
        # ------------------------------------------------------------------
        # Claude Agent SDK path (optional dependency)
        # ------------------------------------------------------------------
        import os

        try:
            from claude_agent_sdk import ClaudeAgentOptions, ClaudeSDKClient
        except ImportError as exc:
            raise ImportError(
                "Utility model routes to Claude but 'claude-agent-sdk' is not "
                "installed. Install it with:  pip install claude-agent-sdk\n"
                "Or set UTILITY_MODEL_ID to an OpenAI-compatible model, e.g. "
                "'openai:gpt-4o-mini'."
            ) from exc

        from core.auth import get_sdk_env_vars, require_auth_token

        oauth_token = require_auth_token()
        os.environ["CLAUDE_CODE_OAUTH_TOKEN"] = oauth_token
        sdk_env = get_sdk_env_vars()

        # Get agent configuration (raises ValueError if unknown type)
        config = get_agent_config(agent_type)

        # Get tools from config (no MCP tools for simple clients)
        allowed_tools = list(config.get("tools", []))

        # Determine thinking budget using the single source of truth (phase_config.py)
        # IMPORTANT: Haiku models do NOT support extended thinking - must be None/0
        is_haiku = "haiku" in model.lower()

        if is_haiku:
            # Haiku doesn't support thinking mode - always disable it
            max_thinking_tokens = None
        elif max_thinking_tokens is None:
            thinking_level = get_default_thinking_level(agent_type)
            max_thinking_tokens = get_thinking_budget(thinking_level)

        return ClaudeSDKClient(
            options=ClaudeAgentOptions(
                model=model,
                system_prompt=system_prompt,
                allowed_tools=allowed_tools,
                max_turns=max_turns,
                cwd=str(cwd.resolve()) if cwd else None,
                env=sdk_env,
                max_thinking_tokens=max_thinking_tokens,
                permission_mode="bypassPermissions",  # Bypass prompts for headless execution
            )
        )

    # ------------------------------------------------------------------
    # Provider path (no SDK required)
    # ------------------------------------------------------------------
    from providers.factory import get_provider

    kwargs: dict[str, Any] = {"model": model}
    # Text providers like OpenAICompatibleProvider don't take working_dir;
    # CLI-style providers (codex/gemini/ollama) and Claude do.
    if provider_name != "openai-compatible":
        kwargs["working_dir"] = cwd
    kwargs.update(get_provider_extra_kwargs(provider_name, model))

    provider = get_provider(provider_name, phase="utility", **kwargs)
    return _SystemPromptWrapper(provider, system_prompt)
