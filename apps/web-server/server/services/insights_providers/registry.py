"""
Provider registry — singleton instances and concurrent detection.
"""

import asyncio
import logging
import time
from pathlib import Path

from .base import ProviderInfo, ProviderStrategy
from .claude_provider import ClaudeProvider
from .codex_provider import CodexProvider
from .gemini_provider import GeminiProvider
from .ollama_provider import OllamaProvider
from .openai_compat_provider import OpenAICompatProvider

logger = logging.getLogger(__name__)

# Singleton provider instances
_providers: dict[str, ProviderStrategy] = {}

_LLM_ENDPOINTS_DB_PATH = Path.home() / ".openmagic-ai" / "data.db"


def _load_saved_endpoints() -> list[tuple[str, str, str | None]]:
    """Read llm_endpoints rows saved via the Settings UI.

    Returns (label, base_url, api_key) triples. Empty list when the
    database or table doesn't exist yet.
    """
    import sqlite3

    if not _LLM_ENDPOINTS_DB_PATH.exists():
        return []
    try:
        conn = sqlite3.connect(str(_LLM_ENDPOINTS_DB_PATH))
        rows = conn.execute(
            "SELECT label, base_url, api_key FROM llm_endpoints "
            "ORDER BY created_at ASC"
        ).fetchall()
        conn.close()
        return [(r[0], r[1], r[2]) for r in rows if r[0] and r[1]]
    except sqlite3.Error as e:
        logger.debug(f"[Registry] Could not load llm_endpoints: {e}")
        return []


def _init_providers() -> None:
    """Lazily initialize all provider singletons."""
    global _providers
    if _providers:
        return

    # OpenAI-first default: OpenAI API (or OPENAI_COMPATIBLE_BASE_URL),
    # with the API key from OPENAI_COMPATIBLE_API_KEY / OPENAI_API_KEY.
    _providers = {
        "openai": OpenAICompatProvider("openai"),
        "claude": ClaudeProvider(),
        "codex": CodexProvider(),
        "gemini": GeminiProvider(),
        "ollama": OllamaProvider(),
        "lmstudio": OpenAICompatProvider("lmstudio"),
        "localai": OpenAICompatProvider("localai"),
        "vllm": OpenAICompatProvider("vllm"),
        "jan": OpenAICompatProvider("jan"),
    }

    # User-saved OpenAI-compatible endpoints (Settings UI) become
    # addressable by their label, e.g. provider "my-vllm".
    for label, base_url, api_key in _load_saved_endpoints():
        if label in _providers:
            continue
        _providers[label] = OpenAICompatProvider(
            label, base_url=base_url, api_key=api_key or None
        )


def get_provider(provider_id: str) -> ProviderStrategy:
    """Get a provider instance by ID. Falls back to OpenAI when unknown."""
    _init_providers()
    provider = _providers.get(provider_id)
    if provider is None:
        logger.warning(
            f"Unknown provider '{provider_id}', falling back to "
            f"'{'openai' if 'openai' in _providers else 'claude'}'"
        )
        provider = _providers.get("openai") or _providers["claude"]
    return provider


def is_openai_compat(provider_id: str) -> bool:
    """True when the provider speaks the OpenAI HTTP chat-completions API."""
    _init_providers()
    provider = _providers.get(provider_id)
    return isinstance(provider, OpenAICompatProvider)


async def _timed_detect(
    provider_id: str, provider: ProviderStrategy
) -> tuple[str, float, ProviderInfo | Exception]:
    """Run a single provider's detect() and record elapsed time."""
    start = time.perf_counter()
    try:
        info = await provider.detect()
        elapsed = time.perf_counter() - start
        return provider_id, elapsed, info
    except Exception as exc:
        elapsed = time.perf_counter() - start
        return provider_id, elapsed, exc


async def detect_all_providers() -> list[ProviderInfo]:
    """Run detection for all providers concurrently."""
    _init_providers()

    total_start = time.perf_counter()

    timed_results = await asyncio.gather(
        *[
            _timed_detect(pid, prov)
            for pid, prov in _providers.items()
        ],
    )

    timings: dict[str, str] = {}
    infos: list[ProviderInfo] = []
    for provider_id, elapsed, result in timed_results:
        timings[provider_id] = f"{elapsed:.3f}s"
        if isinstance(result, Exception):
            logger.warning(f"Provider detection failed for {provider_id}: {result}")
            continue
        infos.append(result)

    total_elapsed = time.perf_counter() - total_start
    timing_details = ", ".join(f"{k}={v}" for k, v in timings.items())
    logger.info(
        f"[Registry] Provider detection completed in {total_elapsed:.2f}s "
        f"({timing_details})"
    )

    return infos
