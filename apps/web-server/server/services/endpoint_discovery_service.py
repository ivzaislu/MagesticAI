"""Background re-scan of auto-discovered LLM endpoints.

Periodically re-probes every ``llm_endpoints`` row with
``auto_discovered = True`` and refreshes its model cache:

- Server alive   -> update ``models_json`` + ``last_seen_at`` (UTC now).
- Server dead    -> leave the row untouched (the UI badge shows offline
  from the live probe; we never delete or blank cached data here).

Manually created endpoints are never touched.

Env config:
  LLM_DISCOVERY_ENABLED            default "true" ("false"/"0" disables)
  LLM_DISCOVERY_INTERVAL_MINUTES   default 15
"""

from __future__ import annotations

import asyncio
import json
import logging
import os
from datetime import UTC, datetime

from sqlalchemy import select

logger = logging.getLogger(__name__)


def _env_flag(name: str, default: bool) -> bool:
    raw = os.environ.get(name)
    if raw is None:
        return default
    return raw.strip().lower() in ("1", "true", "yes", "on")


def _env_int(name: str, default: int) -> int:
    raw = os.environ.get(name)
    if raw is None:
        return default
    try:
        value = int(raw)
        return value if value > 0 else default
    except ValueError:
        return default


def _probe_auto_endpoint(base_url: str, timeout: float = 5.0) -> list[str] | None:
    """Probe one stored auto endpoint; ``None`` when it did not answer.

    Tries the OpenAI shape first (``{base}/v1/models``), then the Ollama
    shape (``{base}/api/tags``) — auto rows do not record which shape they
    were discovered with.
    """
    from .llm_discovery import DiscoveryCandidate, probe_candidate

    models = probe_candidate(
        DiscoveryCandidate("auto", base_url, kind="openai"), timeout
    )
    if models is not None:
        return models
    return probe_candidate(
        DiscoveryCandidate("auto", base_url, kind="ollama"), timeout
    )


class EndpointDiscoveryService:
    """Background poller: refresh models_json/last_seen_at of auto rows."""

    def __init__(self) -> None:
        self.enabled = _env_flag("LLM_DISCOVERY_ENABLED", True)
        self.interval_minutes = _env_int("LLM_DISCOVERY_INTERVAL_MINUTES", 15)
        self._task: asyncio.Task | None = None
        self._stop_event: asyncio.Event | None = None

    # -- lifecycle ---------------------------------------------------------

    def start(self) -> None:
        if not self.enabled:
            logger.info("[LLMDiscovery] Disabled via LLM_DISCOVERY_ENABLED")
            return
        if self._task is not None and not self._task.done():
            return
        self._stop_event = asyncio.Event()
        self._task = asyncio.create_task(self._loop(), name="llm-endpoint-discovery")
        logger.info(
            "[LLMDiscovery] Started (interval=%s min)", self.interval_minutes
        )

    async def stop(self) -> None:
        if self._stop_event is not None:
            self._stop_event.set()
        if self._task is not None:
            self._task.cancel()
            try:
                await self._task
            except (asyncio.CancelledError, Exception):  # pragma: no cover
                pass
            self._task = None
        logger.info("[LLMDiscovery] Stopped")

    async def _loop(self) -> None:
        assert self._stop_event is not None
        # Let the server finish booting before the first scan.
        try:
            await asyncio.wait_for(self._stop_event.wait(), timeout=30)
            return
        except TimeoutError:
            pass
        interval_sec = self.interval_minutes * 60
        while not self._stop_event.is_set():
            try:
                await self.refresh_auto_endpoints()
            except Exception:
                logger.exception("[LLMDiscovery] Refresh cycle failed")
            try:
                await asyncio.wait_for(self._stop_event.wait(), timeout=interval_sec)
                return
            except TimeoutError:
                continue

    # -- work ----------------------------------------------------------------

    async def refresh_auto_endpoints(self) -> int:
        """Re-probe all auto_discovered rows; return how many are alive."""
        from ..database.engine import async_session_factory
        from ..database.models import LLMEndpoint

        alive = 0
        async with async_session_factory() as session:
            result = await session.execute(
                select(LLMEndpoint).where(LLMEndpoint.auto_discovered.is_(True))
            )
            endpoints = list(result.scalars().all())
            if not endpoints:
                return 0

            now = datetime.now(UTC).replace(tzinfo=None)
            probes = await asyncio.gather(
                *(
                    asyncio.to_thread(_probe_auto_endpoint, e.base_url)
                    for e in endpoints
                )
            )
            for endpoint, models in zip(endpoints, probes):
                if models is None:
                    continue  # dead: keep row and cached models as-is
                endpoint.models_json = json.dumps(models)
                endpoint.last_seen_at = now
                alive += 1
            await session.commit()
        return alive


# ---------------------------------------------------------------------------
# Singleton
# ---------------------------------------------------------------------------

_endpoint_discovery_service: EndpointDiscoveryService | None = None


def get_endpoint_discovery_service() -> EndpointDiscoveryService:
    global _endpoint_discovery_service
    if _endpoint_discovery_service is None:
        _endpoint_discovery_service = EndpointDiscoveryService()
    return _endpoint_discovery_service
