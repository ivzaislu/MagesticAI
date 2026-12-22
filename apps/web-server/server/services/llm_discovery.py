"""
Local LLM endpoint discovery scanner.

Probes well-known local inference servers (Ollama, LM Studio, llama.cpp,
vLLM, TabbyAPI) plus any extra hosts from ``LLM_DISCOVERY_HOSTS`` and
reports which ones answered with a model list.

Two response shapes are understood:

- OpenAI-compatible: ``GET {base_url}/v1/models`` -> ``{"data": [{"id": ...}]}``
  (a bare list is also accepted).
- Ollama native: ``GET {base_url}/api/tags`` -> ``{"models": [{"name": ...}]}``.

Probing is synchronous urllib (same pattern as
``routes/llm_endpoints._probe_models``) executed in a thread pool via
``asyncio.to_thread`` so ``discover()`` can poll all candidates in parallel
with a short per-candidate timeout.
"""

from __future__ import annotations

import asyncio
import json
import logging
import os
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import dataclass, field
from typing import Any

logger = logging.getLogger(__name__)

# Per-candidate probe timeout. Local servers answer in milliseconds; keep it
# short so dead candidates do not slow down the scan (routes use 10s).
DEFAULT_TIMEOUT = 1.5

# Env var: CSV of extra hosts, e.g. "192.168.0.50:1234,http://nas:8080/v1".
HOSTS_ENV_VAR = "LLM_DISCOVERY_HOSTS"


@dataclass(frozen=True)
class DiscoveryCandidate:
    """One server to probe.

    ``base_url`` never includes ``/v1`` — that suffix is added by the
    OpenAI-shaped probe.  ``kind`` selects the response mapper.
    """

    name: str
    base_url: str
    kind: str = "openai"  # "openai" | "ollama"


@dataclass
class DiscoveredServer:
    """Result row returned by :func:`discover`."""

    name: str
    base_url: str  # without /v1
    models: list[str] = field(default_factory=list)
    already_connected: bool = False

    def to_dict(self) -> dict[str, Any]:
        return {
            "name": self.name,
            "base_url": self.base_url,
            "models": self.models,
            "already_connected": self.already_connected,
        }


# ---------------------------------------------------------------------------
# Default candidates
# ---------------------------------------------------------------------------

DEFAULT_CANDIDATES: tuple[DiscoveryCandidate, ...] = (
    DiscoveryCandidate("Ollama", "http://127.0.0.1:11434", kind="ollama"),
    DiscoveryCandidate("LM Studio", "http://127.0.0.1:1234/v1"),
    DiscoveryCandidate("llama.cpp", "http://127.0.0.1:8080/v1"),
    DiscoveryCandidate("vLLM", "http://127.0.0.1:8000/v1"),
    DiscoveryCandidate("TabbyAPI", "http://127.0.0.1:5000/v1"),
)


# ---------------------------------------------------------------------------
# Pure parsing helpers (unit-testable, no network)
# ---------------------------------------------------------------------------


def parse_openai_models(data: Any) -> list[str]:
    """Extract model IDs from an OpenAI ``/v1/models`` payload.

    Accepts ``{"data": [{"id": ...} | {"name": ...} | "string", ...]}``
    and a bare list.  Returns ``[]`` for unexpected shapes.
    """
    items: list[Any]
    if isinstance(data, dict) and isinstance(data.get("data"), list):
        items = data["data"]
    elif isinstance(data, list):
        items = data
    else:
        return []

    model_ids: list[str] = []
    for item in items:
        if isinstance(item, dict):
            mid = item.get("id") or item.get("name")
            if isinstance(mid, str):
                model_ids.append(mid)
        elif isinstance(item, str):
            model_ids.append(item)
    return model_ids


def parse_ollama_models(data: Any) -> list[str]:
    """Extract model names from an Ollama ``/api/tags`` payload.

    Accepts ``{"models": [{"name": ...}, ...]}`` (items may also use
    ``model`` or ``id``).  Returns ``[]`` for unexpected shapes.
    """
    if not isinstance(data, dict) or not isinstance(data.get("models"), list):
        return []

    model_names: list[str] = []
    for item in data["models"]:
        if isinstance(item, dict):
            name = item.get("name") or item.get("model") or item.get("id")
            if isinstance(name, str):
                model_names.append(name)
    return model_names


# ---------------------------------------------------------------------------
# Normalization / matching
# ---------------------------------------------------------------------------


def normalize_base_url(url: str) -> str:
    """Normalize a base URL for comparison.

    Strips surrounding whitespace and trailing ``/`` (including ``/v1/``),
    and lowercases scheme + host so ``HTTP://LocalHost:1234/v1`` and
    ``http://localhost:1234`` compare equal.
    """
    url = (url or "").strip()
    if not url:
        return ""
    parsed = urllib.parse.urlsplit(url)
    if not parsed.scheme:
        # Not a full URL (e.g. "host:port") — normalize textually.
        return url.rstrip("/").lower()
    netloc = parsed.netloc.lower()
    path = parsed.path.rstrip("/")
    return f"{parsed.scheme.lower()}://{netloc}{path}"


def match_key(url: str) -> str:
    """Comparison key that also ignores a trailing ``/v1`` suffix.

    Endpoints may be stored with or without the ``/v1`` suffix depending on
    how the user typed them; both must match the same discovered server.
    """
    key = normalize_base_url(url)
    if key.endswith("/v1"):
        key = key[: -len("/v1")]
    return key


def _name_from_host(host: str) -> str:
    """Derive a display name for a custom candidate from its host."""
    try:
        parsed = urllib.parse.urlsplit(host if "//" in host else f"//{host}")
        hostname = parsed.hostname
    except ValueError:
        hostname = None
    return hostname or host.strip() or "Custom"


# ---------------------------------------------------------------------------
# Candidate building
# ---------------------------------------------------------------------------


def build_candidates(hosts: list[str] | None = None) -> list[DiscoveryCandidate]:
    """Default candidates plus any from ``hosts`` / ``LLM_DISCOVERY_HOSTS``.

    Extra entries are treated as OpenAI-compatible servers.  Accepted forms:
    ``host:port``, ``http://host:port``, ``http://host:port/v1``.  Entries
    ending in ``/v1`` are reported without the suffix (see
    :func:`strip_v1_suffix`).
    """
    candidates = list(DEFAULT_CANDIDATES)

    raw_entries: list[str] = []
    if hosts:
        raw_entries.extend(hosts)
    env_value = os.environ.get(HOSTS_ENV_VAR, "")
    if env_value:
        raw_entries.extend(env_value.split(","))

    seen = {match_key(c.base_url) for c in candidates}
    for entry in raw_entries:
        entry = entry.strip()
        if not entry:
            continue
        base_url = entry if "//" in entry else f"http://{entry}"
        base_url = base_url.rstrip("/")
        if match_key(base_url) in seen:
            continue
        seen.add(match_key(base_url))
        candidates.append(
            DiscoveryCandidate(
                name=_name_from_host(entry),
                base_url=strip_v1_suffix(base_url),
            )
        )
    return candidates


def strip_v1_suffix(base_url: str) -> str:
    """Return ``base_url`` without a trailing ``/v1`` (idempotent)."""
    base_url = base_url.rstrip("/")
    if base_url.endswith("/v1"):
        return base_url[: -len("/v1")]
    return base_url


# ---------------------------------------------------------------------------
# Synchronous probes (run in a thread)
# ---------------------------------------------------------------------------


def _fetch_json(url: str, timeout: float) -> Any | None:
    """GET ``url`` and parse JSON.  Returns ``None`` on any failure."""
    req = urllib.request.Request(
        url, headers={"Accept": "application/json"}, method="GET"
    )
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            raw = resp.read().decode("utf-8", errors="replace")
    except (urllib.error.URLError, OSError, ValueError):
        return None
    try:
        return json.loads(raw)
    except json.JSONDecodeError:
        return None


def probe_candidate(candidate: DiscoveryCandidate, timeout: float) -> list[str] | None:
    """Probe one candidate; ``None`` when unreachable or unparseable."""
    if candidate.kind == "ollama":
        data = _fetch_json(f"{candidate.base_url.rstrip('/')}/api/tags", timeout)
        if data is None:
            return None
        models = parse_ollama_models(data)
        # /api/tags answered but had no models array — still a live Ollama.
        return models if isinstance(data, dict) and "models" in data else None

    data = _fetch_json(f"{candidate.base_url.rstrip('/')}/v1/models", timeout)
    if data is None:
        return None
    if not (isinstance(data, dict) and "data" in data) and not isinstance(data, list):
        return None
    return parse_openai_models(data)


# ---------------------------------------------------------------------------
# Public API
# ---------------------------------------------------------------------------


async def discover(
    hosts: list[str] | None = None,
    timeout: float = DEFAULT_TIMEOUT,
    connected_base_urls: list[str] | None = None,
) -> list[dict[str, Any]]:
    """Scan candidates in parallel and return the live ones.

    ``connected_base_urls`` is the list of base URLs the current user
    already has as endpoints; matches (via :func:`match_key`) are flagged
    ``already_connected``.  Dead candidates are simply omitted.

    Returns a list of dicts: ``{name, base_url, models, already_connected}``.
    """
    candidates = build_candidates(hosts)
    connected_keys = {match_key(u) for u in (connected_base_urls or []) if u}

    async def _probe(candidate: DiscoveryCandidate) -> DiscoveredServer | None:
        models = await asyncio.to_thread(probe_candidate, candidate, timeout)
        if models is None:
            return None
        return DiscoveredServer(
            name=candidate.name,
            base_url=strip_v1_suffix(candidate.base_url),
            models=models,
            already_connected=match_key(candidate.base_url) in connected_keys,
        )

    results = await asyncio.gather(*(_probe(c) for c in candidates))
    return [r.to_dict() for r in results if r is not None]
