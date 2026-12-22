"""
LLM Endpoints routes — user-defined OpenAI-compatible LLM endpoints.

Provides CRUD for endpoints (LM Studio, vLLM, OpenRouter, etc.) plus a
``POST /test`` action that probes ``{base_url}/v1/models`` to confirm
reachability and list available models.

Endpoints:
- GET    /api/llm-endpoints           — list current user's endpoints
- POST   /api/llm-endpoints           — create a new endpoint
- POST   /api/llm-endpoints/discover  — scan local inference servers
- GET    /api/llm-endpoints/{id}      — fetch one endpoint
- PUT    /api/llm-endpoints/{id}      — update an endpoint
- DELETE /api/llm-endpoints/{id}      — delete an endpoint
- POST   /api/llm-endpoints/test      — test arbitrary credentials (no save)
- POST   /api/llm-endpoints/{id}/test — test stored credentials
"""

from __future__ import annotations

import json
import logging
import urllib.error
import urllib.request
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from fastapi import APIRouter, Depends, HTTPException, status
from pydantic import BaseModel, Field, HttpUrl
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from ..config import get_settings
from ..database import LLMEndpoint, User
from ..database.engine import get_db
from ..services.llm_discovery import discover, match_key
from .auth_routes import get_current_user

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/api/llm-endpoints", tags=["LLM Endpoints"])

# Mask everything but the last 4 chars when returning an api_key to the UI
_API_KEY_TAIL_LEN = 4


_BACKEND_ENV_FILE = (
    Path(__file__).resolve().parents[3] / "backend" / ".env"
)


def _configured_base_url() -> str:
    """Where this app's own LLM traffic goes, for discovery purposes.

    Prefers the web-server settings; falls back to ``apps/backend/.env``
    (read without mutating ``os.environ``) because that is the documented
    home of ``OPENAI_COMPATIBLE_BASE_URL`` in the project layout.
    """
    configured = (get_settings().OPENAI_COMPATIBLE_BASE_URL or "").strip()
    if configured:
        return configured
    if _BACKEND_ENV_FILE.exists():
        try:
            from dotenv import dotenv_values

            raw = dotenv_values(_BACKEND_ENV_FILE).get(
                "OPENAI_COMPATIBLE_BASE_URL"
            )
            return (raw or "").strip()
        except OSError:
            pass
    return ""


def _discover_hosts(extra_hosts: list[str] | None) -> list[str] | None:
    """Merge caller-supplied hosts with the server's configured endpoint.

    ``OPENAI_COMPATIBLE_BASE_URL`` (e.g. a local LLM on a dynamic port such
    as Strata) is always offered as a discovery candidate, so one UI click
    can find the very server this app is already configured to use.
    """
    hosts = list(extra_hosts) if extra_hosts else []
    configured = _configured_base_url()
    if configured:
        hosts.append(configured)
    return hosts or None


# ---------------------------------------------------------------------------
# Schemas
# ---------------------------------------------------------------------------


class EndpointCreate(BaseModel):
    label: str = Field(min_length=1, max_length=255)
    base_url: HttpUrl
    api_key: str | None = Field(default=None, max_length=512)
    default_model: str = Field(min_length=1, max_length=255)
    headers: dict[str, str] | None = None
    auto_discovered: bool = False
    models: list[str] | None = Field(default=None, max_length=500)


class EndpointUpdate(BaseModel):
    label: str | None = Field(default=None, min_length=1, max_length=255)
    base_url: HttpUrl | None = None
    api_key: str | None = Field(default=None, max_length=512)
    default_model: str | None = Field(default=None, min_length=1, max_length=255)
    headers: dict[str, str] | None = None


class EndpointTestRequest(BaseModel):
    """For testing arbitrary credentials before saving."""

    base_url: HttpUrl
    api_key: str | None = None
    headers: dict[str, str] | None = None


class EndpointResponse(BaseModel):
    id: str
    label: str
    base_url: str
    api_key_preview: str | None
    default_model: str
    headers: dict[str, str] | None
    auto_discovered: bool = False
    models: list[str] = []
    last_seen_at: str | None = None
    created_at: str
    updated_at: str


class DiscoverRequest(BaseModel):
    """Optional body for POST /discover (empty body = default candidates)."""

    hosts: list[str] = Field(default_factory=list, max_length=50)


class DiscoverResult(BaseModel):
    name: str
    base_url: str
    models: list[str] = []
    already_connected: bool = False


class DiscoverResponse(BaseModel):
    results: list[DiscoverResult]


class EndpointTestResponse(BaseModel):
    ok: bool
    status_code: int | None = None
    models: list[str] = []
    error: str | None = None


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _mask_key(key: str | None) -> str | None:
    """Return a masked preview of the API key (last 4 chars shown)."""
    if not key:
        return None
    if len(key) <= _API_KEY_TAIL_LEN:
        return "*" * len(key)
    return "*" * (len(key) - _API_KEY_TAIL_LEN) + key[-_API_KEY_TAIL_LEN:]


def _to_response(endpoint: LLMEndpoint) -> EndpointResponse:
    headers: dict[str, str] | None = None
    if endpoint.headers_json:
        try:
            headers = json.loads(endpoint.headers_json)
        except json.JSONDecodeError:
            headers = None
    models: list[str] = []
    if endpoint.models_json:
        try:
            parsed_models = json.loads(endpoint.models_json)
            if isinstance(parsed_models, list):
                models = [str(m) for m in parsed_models]
        except json.JSONDecodeError:
            logger.warning("Invalid models_json for endpoint %s", endpoint.id)
    return EndpointResponse(
        id=endpoint.id,
        label=endpoint.label,
        base_url=endpoint.base_url,
        api_key_preview=_mask_key(endpoint.api_key),
        default_model=endpoint.default_model,
        headers=headers,
        auto_discovered=bool(endpoint.auto_discovered),
        models=models,
        last_seen_at=(
            endpoint.last_seen_at.isoformat() if endpoint.last_seen_at else None
        ),
        created_at=endpoint.created_at.isoformat(),
        updated_at=endpoint.updated_at.isoformat(),
    )


def _utcnow_naive() -> datetime:
    """UTC "now" without tzinfo — the DateTime column stores naive values."""
    return datetime.now(UTC).replace(tzinfo=None)


async def _find_endpoint_by_base_url(
    db: AsyncSession, user_id: str, base_url: str
) -> LLMEndpoint | None:
    """Find one of the user's endpoints whose base_url matches (normalized).

    Comparison ignores trailing slashes and a trailing ``/v1`` so the same
    server typed either way maps to a single row.
    """
    target = match_key(base_url)
    if not target:
        return None
    result = await db.execute(
        select(LLMEndpoint).where(LLMEndpoint.user_id == user_id)
    )
    for endpoint in result.scalars().all():
        if match_key(endpoint.base_url) == target:
            return endpoint
    return None


async def _resolve_auto_label(
    db: AsyncSession, user_id: str, label: str
) -> str:
    """Build a collision-free label for an auto-discovered endpoint.

    Ensures the " (auto)" suffix and appends ``-2``, ``-3``, ... when the
    unique(user_id, label) constraint would be violated.
    """
    if not label.lower().endswith("(auto)"):
        label = f"{label} (auto)"
    result = await db.execute(
        select(LLMEndpoint.label).where(LLMEndpoint.user_id == user_id)
    )
    taken = set(result.scalars().all())
    if label not in taken:
        return label
    for i in range(2, 52):
        candidate = f"{label}-{i}"
        if candidate not in taken:
            return candidate
    raise HTTPException(
        status_code=status.HTTP_409_CONFLICT,
        detail=f"Too many auto endpoints for {label!r}",
    )


def _probe_models(
    base_url: str,
    api_key: str | None,
    headers: dict[str, str] | None,
    timeout: int = 10,
) -> EndpointTestResponse:
    """Synchronous probe of ``{base_url}/v1/models``.

    Returns an ``EndpointTestResponse`` describing reachability, status code,
    and available model IDs.  Catches all network errors so the caller gets
    structured feedback instead of an exception.
    """
    url = f"{base_url.rstrip('/')}/v1/models"
    req_headers: dict[str, str] = {"Accept": "application/json"}
    if api_key:
        req_headers["Authorization"] = f"Bearer {api_key}"
    if headers:
        req_headers.update(headers)

    req = urllib.request.Request(url, headers=req_headers, method="GET")
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            status_code = resp.getcode()
            raw = resp.read().decode("utf-8", errors="replace")
    except urllib.error.HTTPError as exc:
        return EndpointTestResponse(
            ok=False,
            status_code=exc.code,
            error=f"HTTP {exc.code} {exc.reason}",
        )
    except urllib.error.URLError as exc:
        return EndpointTestResponse(
            ok=False,
            error=f"Connection failed: {exc.reason}",
        )
    except Exception as exc:  # pragma: no cover - defensive
        return EndpointTestResponse(ok=False, error=f"Unexpected error: {exc}")

    try:
        data = json.loads(raw)
    except json.JSONDecodeError:
        return EndpointTestResponse(
            ok=False,
            status_code=status_code,
            error="Response is not JSON",
        )

    # OpenAI shape: {"data": [{"id": "..."}, ...]}
    # Some servers return a bare list.
    items: list[Any]
    if isinstance(data, dict) and isinstance(data.get("data"), list):
        items = data["data"]
    elif isinstance(data, list):
        items = data
    else:
        return EndpointTestResponse(
            ok=False,
            status_code=status_code,
            error="Unexpected response shape (no 'data' array)",
        )

    model_ids: list[str] = []
    for item in items:
        if isinstance(item, dict):
            mid = item.get("id") or item.get("name")
            if isinstance(mid, str):
                model_ids.append(mid)
        elif isinstance(item, str):
            model_ids.append(item)

    return EndpointTestResponse(ok=True, status_code=status_code, models=model_ids)


async def _get_owned_endpoint(
    endpoint_id: str, user: User, db: AsyncSession
) -> LLMEndpoint:
    result = await db.execute(
        select(LLMEndpoint).where(
            LLMEndpoint.id == endpoint_id, LLMEndpoint.user_id == user.id
        )
    )
    endpoint = result.scalar_one_or_none()
    if not endpoint:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND, detail="Endpoint not found"
        )
    return endpoint


# ---------------------------------------------------------------------------
# Routes
# ---------------------------------------------------------------------------


@router.get("", response_model=list[EndpointResponse])
async def list_endpoints(
    user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
) -> list[EndpointResponse]:
    result = await db.execute(
        select(LLMEndpoint)
        .where(LLMEndpoint.user_id == user.id)
        .order_by(LLMEndpoint.created_at.desc())
    )
    endpoints = result.scalars().all()
    return [_to_response(e) for e in endpoints]


@router.post(
    "",
    response_model=EndpointResponse,
    status_code=status.HTTP_201_CREATED,
)
async def create_endpoint(
    body: EndpointCreate,
    user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
) -> EndpointResponse:
    if body.auto_discovered:
        # Upsert: reconnecting to a server that is already stored must not
        # 409 — refresh the model cache / last_seen_at and return the row.
        existing = await _find_endpoint_by_base_url(
            db, user.id, str(body.base_url)
        )
        if existing is not None:
            if body.models:
                existing.models_json = json.dumps(body.models)
            existing.last_seen_at = _utcnow_naive()
            try:
                await db.commit()
            except Exception as exc:
                await db.rollback()
                logger.warning("Failed to update auto endpoint: %s", exc)
                raise HTTPException(
                    status_code=status.HTTP_409_CONFLICT,
                    detail="Update conflict",
                ) from exc
            await db.refresh(existing)
            return _to_response(existing)

    label = body.label
    if body.auto_discovered:
        label = await _resolve_auto_label(db, user.id, body.label)

    endpoint = LLMEndpoint(
        user_id=user.id,
        label=label,
        base_url=str(body.base_url),
        api_key=body.api_key,
        default_model=body.default_model,
        headers_json=json.dumps(body.headers) if body.headers else None,
        auto_discovered=body.auto_discovered,
        models_json=json.dumps(body.models) if body.models else None,
        last_seen_at=_utcnow_naive() if body.auto_discovered else None,
    )
    db.add(endpoint)
    try:
        await db.commit()
    except Exception as exc:  # likely UniqueConstraint violation
        await db.rollback()
        logger.warning("Failed to create LLM endpoint: %s", exc)
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="An endpoint with that label already exists",
        ) from exc
    await db.refresh(endpoint)
    return _to_response(endpoint)


@router.post("/discover", response_model=DiscoverResponse)
async def discover_local_llm_servers(
    body: DiscoverRequest | None = None,
    user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
) -> DiscoverResponse:
    """Scan local inference servers and report the live ones.

    Optional body ``{"hosts": ["host:port", ...]}`` extends the default
    candidate list (Ollama, LM Studio, llama.cpp, vLLM, TabbyAPI).  Results
    already stored as endpoints for the current user are flagged
    ``already_connected``.
    """
    hosts = _discover_hosts(body.hosts if body else None)
    result = await db.execute(
        select(LLMEndpoint.base_url).where(LLMEndpoint.user_id == user.id)
    )
    connected_base_urls = list(result.scalars().all())
    results = await discover(
        hosts=hosts, connected_base_urls=connected_base_urls
    )
    return DiscoverResponse(results=results)


@router.get("/{endpoint_id}", response_model=EndpointResponse)
async def get_endpoint(
    endpoint_id: str,
    user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
) -> EndpointResponse:
    endpoint = await _get_owned_endpoint(endpoint_id, user, db)
    return _to_response(endpoint)


@router.put("/{endpoint_id}", response_model=EndpointResponse)
async def update_endpoint(
    endpoint_id: str,
    body: EndpointUpdate,
    user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
) -> EndpointResponse:
    endpoint = await _get_owned_endpoint(endpoint_id, user, db)

    if body.label is not None:
        endpoint.label = body.label
    if body.base_url is not None:
        endpoint.base_url = str(body.base_url)
    if body.api_key is not None:
        # Empty string clears the key; non-empty replaces it
        endpoint.api_key = body.api_key or None
    if body.default_model is not None:
        endpoint.default_model = body.default_model
    if body.headers is not None:
        endpoint.headers_json = json.dumps(body.headers) if body.headers else None

    try:
        await db.commit()
    except Exception as exc:
        await db.rollback()
        logger.warning("Failed to update LLM endpoint: %s", exc)
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="Update conflict (duplicate label?)",
        ) from exc
    await db.refresh(endpoint)
    return _to_response(endpoint)


@router.delete("/{endpoint_id}", status_code=status.HTTP_204_NO_CONTENT)
async def delete_endpoint(
    endpoint_id: str,
    user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
) -> None:
    endpoint = await _get_owned_endpoint(endpoint_id, user, db)
    await db.delete(endpoint)
    await db.commit()


@router.post("/test", response_model=EndpointTestResponse)
async def test_arbitrary(
    body: EndpointTestRequest,
    user: User = Depends(get_current_user),
) -> EndpointTestResponse:
    """Test arbitrary credentials before saving (used by the 'Test' button)."""
    import asyncio

    return await asyncio.to_thread(
        _probe_models, str(body.base_url), body.api_key, body.headers
    )


@router.post("/{endpoint_id}/test", response_model=EndpointTestResponse)
async def test_stored(
    endpoint_id: str,
    user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
) -> EndpointTestResponse:
    """Test the credentials of a stored endpoint."""
    import asyncio

    endpoint = await _get_owned_endpoint(endpoint_id, user, db)
    headers: dict[str, str] | None = None
    if endpoint.headers_json:
        try:
            headers = json.loads(endpoint.headers_json)
        except json.JSONDecodeError:
            headers = None
    return await asyncio.to_thread(
        _probe_models, endpoint.base_url, endpoint.api_key, headers
    )
