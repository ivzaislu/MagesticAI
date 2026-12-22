"""Tests for local LLM endpoint discovery (services/llm_discovery.py,
routes/llm_endpoints.py discover/upsert, database migration, and the
background endpoint_discovery_service).

Follows the root-test pattern of tests/test_skills_service.py: apps/web-server
is prepended to sys.path so ``server`` imports as a package.

All databases live in tmp_path; no real ~/.openmagic-ai data is touched.
"""

import asyncio
import json
import socket
import sys
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import pytest

# Insert apps/web-server (parent of server/) so `server` loads as a package
sys.path.insert(0, str(Path(__file__).parent.parent / "apps" / "web-server"))

from server.database.engine import _ensure_llm_endpoint_columns  # noqa: E402
from server.services.llm_discovery import (  # noqa: E402
    DEFAULT_CANDIDATES,
    DiscoveryCandidate,
    build_candidates,
    discover,
    match_key,
    normalize_base_url,
    parse_ollama_models,
    parse_openai_models,
    probe_candidate,
    strip_v1_suffix,
)

# ---------------------------------------------------------------------------
# Mock HTTP server (OpenAI /v1/models + Ollama /api/tags shapes)
# ---------------------------------------------------------------------------


class _MockHandler(BaseHTTPRequestHandler):
    def do_GET(self):  # noqa: N802 (http.server API)
        if self.path == "/v1/models":
            self._send_json({"data": [{"id": "mock-openai-model"}]})
        elif self.path == "/api/tags":
            self._send_json({"models": [{"name": "mock-ollama-model"}]})
        else:
            self.send_error(404)

    def _send_json(self, payload):
        body = json.dumps(payload).encode("utf-8")
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, *args):  # silence request logging
        pass


@pytest.fixture
def mock_server():
    """ThreadingHTTPServer on an ephemeral port; yields its root URL."""
    server = ThreadingHTTPServer(("127.0.0.1", 0), _MockHandler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        yield f"http://127.0.0.1:{server.server_address[1]}"
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=5)


@pytest.fixture
def dead_url():
    """A URL on a port nothing listens on (bound then released)."""
    sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    sock.bind(("127.0.0.1", 0))
    port = sock.getsockname()[1]
    sock.close()
    return f"http://127.0.0.1:{port}"


# ---------------------------------------------------------------------------
# Pure parsing helpers
# ---------------------------------------------------------------------------


class TestParsers:
    def test_parse_openai_models_data_array(self):
        data = {"data": [{"id": "gpt-4o"}, {"id": "llama3"}, {"name": "x"}]}
        assert parse_openai_models(data) == ["gpt-4o", "llama3", "x"]

    def test_parse_openai_models_bare_list(self):
        assert parse_openai_models(["a", {"id": "b"}]) == ["a", "b"]

    def test_parse_openai_models_bad_shape(self):
        assert parse_openai_models({"error": "nope"}) == []
        assert parse_openai_models("junk") == []

    def test_parse_ollama_models(self):
        data = {"models": [{"name": "qwen3:8b"}, {"name": "llama3"}]}
        assert parse_ollama_models(data) == ["qwen3:8b", "llama3"]

    def test_parse_ollama_models_bad_shape(self):
        assert parse_ollama_models({"data": []}) == []
        assert parse_ollama_models(None) == []


class TestNormalization:
    def test_normalize_strips_trailing_slash(self):
        assert normalize_base_url("http://127.0.0.1:1234/v1/") == (
            "http://127.0.0.1:1234/v1"
        )

    def test_normalize_lowercases_host(self):
        assert normalize_base_url("HTTP://LocalHost:1234") == (
            "http://localhost:1234"
        )

    def test_match_key_ignores_v1_suffix(self):
        assert match_key("http://127.0.0.1:1234/v1") == match_key(
            "http://127.0.0.1:1234/"
        )

    def test_strip_v1_suffix(self):
        assert strip_v1_suffix("http://h:1/v1/") == "http://h:1"
        assert strip_v1_suffix("http://h:1") == "http://h:1"


class TestBuildCandidates:
    def test_defaults_present(self):
        names = {c.name for c in DEFAULT_CANDIDATES}
        assert names == {"Ollama", "LM Studio", "llama.cpp", "vLLM", "TabbyAPI"}
        ollama = next(c for c in DEFAULT_CANDIDATES if c.kind == "ollama")
        assert ollama.base_url == "http://127.0.0.1:11434"

    def test_env_hosts_added(self, monkeypatch):
        monkeypatch.setenv(
            "LLM_DISCOVERY_HOSTS", "192.168.0.50:1234, http://nas:8080/v1"
        )
        candidates = build_candidates()
        urls = [c.base_url for c in candidates]
        assert "http://192.168.0.50:1234" in urls
        # /v1 suffix stripped from reported base_url
        assert "http://nas:8080" in urls
        # name derived from host
        nas = next(c for c in candidates if c.base_url == "http://nas:8080")
        assert nas.name == "nas"

    def test_duplicate_env_host_skipped(self, monkeypatch):
        monkeypatch.setenv("LLM_DISCOVERY_HOSTS", "127.0.0.1:1234/v1")
        candidates = build_candidates()
        lm_studio = [c for c in candidates if c.name == "LM Studio"]
        assert len(lm_studio) == 1


# ---------------------------------------------------------------------------
# Scanner against a mock HTTP server
# ---------------------------------------------------------------------------


class TestDiscover:
    def test_finds_live_custom_host_parses_models(self, mock_server, dead_url):
        results = asyncio.run(
            discover(hosts=[f"{mock_server}/v1", dead_url], timeout=1.0)
        )
        by_url = {r["base_url"]: r for r in results}
        assert mock_server in by_url
        assert by_url[mock_server]["models"] == ["mock-openai-model"]
        assert by_url[mock_server]["already_connected"] is False
        # dead candidate is cut off
        assert dead_url not in by_url

    def test_ollama_shape_probe(self, mock_server):
        candidate = DiscoveryCandidate("mock", mock_server, kind="ollama")
        models = probe_candidate(candidate, timeout=1.0)
        assert models == ["mock-ollama-model"]

    def test_already_connected_flag(self, mock_server):
        results = asyncio.run(
            discover(
                hosts=[f"{mock_server}/v1"],
                timeout=1.0,
                connected_base_urls=[f"{mock_server}/"],  # trailing slash variant
            )
        )
        by_url = {r["base_url"]: r for r in results}
        assert by_url[mock_server]["already_connected"] is True

    def test_default_candidates_do_not_break_custom(self, mock_server, dead_url):
        """Default ports may or may not answer locally; custom results stand."""
        results = asyncio.run(discover(hosts=[dead_url], timeout=0.5))
        assert all(r["base_url"] != dead_url for r in results)


# ---------------------------------------------------------------------------
# Routes + upsert (httpx ASGITransport, tmp sqlite db)
# ---------------------------------------------------------------------------


def _make_test_app(tmp_path: Path):
    """Build (app, engine, user) wired to a tmp sqlite database."""
    from fastapi import FastAPI
    from server.database import Base, User
    from server.database.engine import get_db
    from server.routes.auth_routes import get_current_user
    from server.routes.llm_endpoints import router
    from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

    db_path = tmp_path / "test.db"
    engine = create_async_engine(f"sqlite+aiosqlite:///{db_path}")
    session_factory = async_sessionmaker(engine, expire_on_commit=False)

    app = FastAPI()
    app.include_router(router)

    user = User(
        id="test-user",
        email="test@example.com",
        name="Test",
        password_hash="x",
        role="user",
        is_active=True,
    )

    async def override_get_db():
        async with session_factory() as session:
            yield session

    app.dependency_overrides[get_db] = override_get_db
    app.dependency_overrides[get_current_user] = lambda: user
    return app, engine, session_factory, user


class TestDiscoverHostsHelper:
    def test_configured_base_url_always_included(self, monkeypatch):
        from server.routes import llm_endpoints as routes

        class _FakeSettings:
            OPENAI_COMPATIBLE_BASE_URL = "http://127.0.0.1:47831"

        monkeypatch.setattr(routes, "get_settings", lambda: _FakeSettings())
        hosts = routes._discover_hosts(None)
        assert hosts == ["http://127.0.0.1:47831"]

    def test_backend_env_fallback_when_settings_empty(
        self, monkeypatch, tmp_path
    ):
        """Empty web-server settings fall back to apps/backend/.env."""
        from server.routes import llm_endpoints as routes

        class _FakeSettings:
            OPENAI_COMPATIBLE_BASE_URL = ""

        backend_env = tmp_path / "backend" / ".env"
        backend_env.parent.mkdir()
        backend_env.write_text(
            "OPENAI_COMPATIBLE_BASE_URL=http://127.0.0.1:47831\n",
            encoding="utf-8",
        )
        monkeypatch.setattr(routes, "get_settings", lambda: _FakeSettings())
        monkeypatch.setattr(routes, "_BACKEND_ENV_FILE", backend_env)
        hosts = routes._discover_hosts(None)
        assert hosts == ["http://127.0.0.1:47831"]

    def test_backend_env_fallback_missing_file(self, monkeypatch, tmp_path):
        from server.routes import llm_endpoints as routes

        class _FakeSettings:
            OPENAI_COMPATIBLE_BASE_URL = ""

        monkeypatch.setattr(routes, "get_settings", lambda: _FakeSettings())
        monkeypatch.setattr(
            routes, "_BACKEND_ENV_FILE", tmp_path / "nope" / ".env"
        )
        assert routes._configured_base_url() == ""
        assert routes._discover_hosts(None) is None

    def test_user_hosts_merged_with_configured(self, monkeypatch, tmp_path):
        from server.routes import llm_endpoints as routes

        class _FakeSettings:
            OPENAI_COMPATIBLE_BASE_URL = "http://127.0.0.1:47831"

        monkeypatch.setattr(routes, "get_settings", lambda: _FakeSettings())
        monkeypatch.setattr(
            routes, "_BACKEND_ENV_FILE", tmp_path / "nonexistent" / ".env"
        )
        hosts = routes._discover_hosts(["127.0.0.1:9999"])
        assert hosts == ["127.0.0.1:9999", "http://127.0.0.1:47831"]

    def test_empty_config_and_no_hosts_returns_none(self, monkeypatch, tmp_path):
        from server.routes import llm_endpoints as routes

        class _FakeSettings:
            OPENAI_COMPATIBLE_BASE_URL = "  "

        monkeypatch.setattr(routes, "get_settings", lambda: _FakeSettings())
        monkeypatch.setattr(
            routes, "_BACKEND_ENV_FILE", tmp_path / "nonexistent" / ".env"
        )
        assert routes._discover_hosts(None) is None
        assert routes._discover_hosts([]) is None


class TestRoutes:
    def test_auto_create_and_upsert_idempotent(self, tmp_path, mock_server):
        import httpx

        async def run():
            app, engine, session_factory, user = _make_test_app(tmp_path)
            from server.database import Base

            async with engine.begin() as conn:
                await conn.run_sync(Base.metadata.create_all)
            async with session_factory() as session:
                session.add(user)
                await session.commit()

            transport = httpx.ASGITransport(app=app)
            async with httpx.AsyncClient(
                transport=transport, base_url="http://test"
            ) as client:
                body = {
                    "label": "Mock",
                    "base_url": f"{mock_server}/v1",
                    "default_model": "mock-openai-model",
                    "auto_discovered": True,
                    "models": ["mock-openai-model"],
                }
                resp1 = await client.post("/api/llm-endpoints", json=body)
                assert resp1.status_code == 201, resp1.text
                data1 = resp1.json()
                assert data1["auto_discovered"] is True
                assert data1["label"] == "Mock (auto)"
                assert data1["models"] == ["mock-openai-model"]
                assert data1["last_seen_at"] is not None

                # Reconnect with a refreshed model list: same row, updated.
                body2 = dict(body, models=["mock-openai-model", "new-model"])
                resp2 = await client.post("/api/llm-endpoints", json=body2)
                assert resp2.status_code == 201, resp2.text
                data2 = resp2.json()
                assert data2["id"] == data1["id"]
                assert data2["models"] == ["mock-openai-model", "new-model"]

                listing = await client.get("/api/llm-endpoints")
                assert listing.status_code == 200
                assert len(listing.json()) == 1

            await engine.dispose()

        asyncio.run(run())

    def test_auto_upsert_matches_with_and_without_v1(self, tmp_path, mock_server):
        import httpx

        async def run():
            app, engine, session_factory, user = _make_test_app(tmp_path)
            from server.database import Base

            async with engine.begin() as conn:
                await conn.run_sync(Base.metadata.create_all)
            async with session_factory() as session:
                session.add(user)
                await session.commit()

            transport = httpx.ASGITransport(app=app)
            async with httpx.AsyncClient(
                transport=transport, base_url="http://test"
            ) as client:
                # Stored WITH /v1 ...
                resp = await client.post(
                    "/api/llm-endpoints",
                    json={
                        "label": "V1Store",
                        "base_url": f"{mock_server}/v1/",
                        "default_model": "m",
                        "auto_discovered": True,
                    },
                )
                assert resp.status_code == 201, resp.text
                first_id = resp.json()["id"]

                # ... reconnected WITHOUT /v1 -> upsert, not duplicate.
                resp2 = await client.post(
                    "/api/llm-endpoints",
                    json={
                        "label": "V1Store",
                        "base_url": mock_server,
                        "default_model": "m",
                        "auto_discovered": True,
                    },
                )
                assert resp2.status_code == 201, resp2.text
                assert resp2.json()["id"] == first_id

                listing = await client.get("/api/llm-endpoints")
                assert len(listing.json()) == 1

            await engine.dispose()

        asyncio.run(run())

    def test_auto_label_collision_gets_suffix(self, tmp_path):
        import httpx

        async def run():
            app, engine, session_factory, user = _make_test_app(tmp_path)
            from server.database import Base

            async with engine.begin() as conn:
                await conn.run_sync(Base.metadata.create_all)
            async with session_factory() as session:
                session.add(user)
                await session.commit()

            transport = httpx.ASGITransport(app=app)
            async with httpx.AsyncClient(
                transport=transport, base_url="http://test"
            ) as client:
                # A manual endpoint already owns "LM Studio (auto)".
                resp = await client.post(
                    "/api/llm-endpoints",
                    json={
                        "label": "LM Studio (auto)",
                        "base_url": "http://127.0.0.1:1234",
                        "default_model": "m",
                    },
                )
                assert resp.status_code == 201, resp.text

                # Auto connect to a different server with the same name.
                resp2 = await client.post(
                    "/api/llm-endpoints",
                    json={
                        "label": "LM Studio",
                        "base_url": "http://127.0.0.1:1235",
                        "default_model": "m",
                        "auto_discovered": True,
                    },
                )
                assert resp2.status_code == 201, resp2.text
                assert resp2.json()["label"] == "LM Studio (auto)-2"

            await engine.dispose()

        asyncio.run(run())

    def test_discover_route(self, tmp_path, mock_server, dead_url):
        import httpx

        async def run():
            app, engine, session_factory, user = _make_test_app(tmp_path)
            from server.database import Base

            async with engine.begin() as conn:
                await conn.run_sync(Base.metadata.create_all)
            async with session_factory() as session:
                session.add(user)
                await session.commit()

            transport = httpx.ASGITransport(app=app)
            async with httpx.AsyncClient(
                transport=transport, base_url="http://test"
            ) as client:
                # No body -> defaults only; must not 500 even if all dead.
                resp = await client.post("/api/llm-endpoints/discover")
                assert resp.status_code == 200, resp.text
                assert "results" in resp.json()

                resp2 = await client.post(
                    "/api/llm-endpoints/discover",
                    json={"hosts": [f"{mock_server}/v1", dead_url]},
                )
                assert resp2.status_code == 200, resp2.text
                results = resp2.json()["results"]
                by_url = {r["base_url"]: r for r in results}
                assert mock_server in by_url
                assert by_url[mock_server]["models"] == ["mock-openai-model"]
                assert by_url[mock_server]["already_connected"] is False
                assert dead_url not in by_url

                # Connect it, then discover again -> already_connected True.
                resp3 = await client.post(
                    "/api/llm-endpoints",
                    json={
                        "label": "Mock",
                        "base_url": f"{mock_server}/v1",
                        "default_model": "mock-openai-model",
                        "auto_discovered": True,
                        "models": ["mock-openai-model"],
                    },
                )
                assert resp3.status_code == 201, resp3.text
                resp4 = await client.post(
                    "/api/llm-endpoints/discover",
                    json={"hosts": [f"{mock_server}/v1"]},
                )
                results4 = resp4.json()["results"]
                by_url4 = {r["base_url"]: r for r in results4}
                assert by_url4[mock_server]["already_connected"] is True

            await engine.dispose()

        asyncio.run(run())


# ---------------------------------------------------------------------------
# Column migration on an existing (old-schema) database
# ---------------------------------------------------------------------------

_OLD_SCHEMA = """
CREATE TABLE llm_endpoints (
    id VARCHAR(36) NOT NULL,
    user_id VARCHAR(36) NOT NULL,
    label VARCHAR(255) NOT NULL,
    base_url VARCHAR(1024) NOT NULL,
    api_key TEXT,
    default_model VARCHAR(255) NOT NULL,
    headers_json TEXT,
    created_at DATETIME NOT NULL,
    updated_at DATETIME NOT NULL,
    PRIMARY KEY (id)
)
"""


class TestMigration:
    def _legacy_db(self, tmp_path: Path) -> Path:
        """Create a sqlite file with the OLD llm_endpoints schema + one row."""
        from sqlalchemy import create_engine

        db_path = tmp_path / "old.db"
        engine = create_engine(f"sqlite:///{db_path}")
        with engine.begin() as conn:
            conn.exec_driver_sql(_OLD_SCHEMA)
            conn.exec_driver_sql(
                "INSERT INTO llm_endpoints VALUES "
                "('id-1', 'user-1', 'Old Label', 'http://127.0.0.1:1234', "
                "NULL, 'm', NULL, '2026-01-01 00:00:00', '2026-01-01 00:00:00')"
            )
        engine.dispose()
        return db_path

    def test_adds_missing_columns_preserving_data(self, tmp_path):
        from sqlalchemy import create_engine, text

        db_path = self._legacy_db(tmp_path)
        engine = create_engine(f"sqlite:///{db_path}")

        with engine.begin() as conn:
            _ensure_llm_endpoint_columns(conn)  # commits with the block

        with engine.connect() as conn:
            cols = {
                row[1]
                for row in conn.execute(text("PRAGMA table_info(llm_endpoints)"))
            }
            assert {"auto_discovered", "models_json", "last_seen_at"} <= cols

            row = conn.execute(
                text(
                    "SELECT label, base_url, auto_discovered, models_json, "
                    "last_seen_at FROM llm_endpoints WHERE id = 'id-1'"
                )
            ).fetchone()
            assert tuple(row) == ("Old Label", "http://127.0.0.1:1234", 0, None, None)

        # Idempotent: second run is a no-op, data still intact.
        with engine.begin() as conn:
            _ensure_llm_endpoint_columns(conn)

        with engine.connect() as conn:
            count = conn.execute(
                text("SELECT COUNT(*) FROM llm_endpoints")
            ).scalar_one()
            assert count == 1
        engine.dispose()

    def test_no_table_is_noop(self, tmp_path):
        from sqlalchemy import create_engine

        db_path = tmp_path / "empty.db"
        engine = create_engine(f"sqlite:///{db_path}")
        with engine.begin() as conn:
            _ensure_llm_endpoint_columns(conn)  # must not raise
        engine.dispose()


# ---------------------------------------------------------------------------
# Background refresh service
# ---------------------------------------------------------------------------


class TestBackgroundRefresh:
    def test_refresh_updates_alive_leaves_dead(self, tmp_path, mock_server, dead_url, monkeypatch):
        import httpx  # noqa: F401  (ensure httpx present for route imports)
        import server.database.engine as db_engine
        from server.database import Base, LLMEndpoint
        from server.services.endpoint_discovery_service import (
            EndpointDiscoveryService,
        )
        from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

        async def run():
            db_path = tmp_path / "svc.db"
            engine = create_async_engine(f"sqlite+aiosqlite:///{db_path}")
            session_factory = async_sessionmaker(engine, expire_on_commit=False)
            monkeypatch.setattr(db_engine, "async_session_factory", session_factory)

            async with engine.begin() as conn:
                await conn.run_sync(Base.metadata.create_all)

            async with session_factory() as session:
                session.add_all(
                    [
                        LLMEndpoint(
                            user_id="u1",
                            label="Alive (auto)",
                            base_url=mock_server,
                            default_model="m",
                            auto_discovered=True,
                            models_json=None,
                            last_seen_at=None,
                        ),
                        LLMEndpoint(
                            user_id="u1",
                            label="Dead (auto)",
                            base_url=dead_url,
                            default_model="m",
                            auto_discovered=True,
                            models_json='["stale-model"]',
                            last_seen_at=None,
                        ),
                        LLMEndpoint(
                            user_id="u1",
                            label="Manual",
                            base_url=mock_server,
                            default_model="m",
                            auto_discovered=False,
                        ),
                    ]
                )
                await session.commit()

            service = EndpointDiscoveryService()
            alive = await service.refresh_auto_endpoints()
            assert alive == 1

            from sqlalchemy import select

            async with session_factory() as session:
                rows = {
                    e.label: (
                        e.models_json,
                        e.last_seen_at,
                    )
                    for e in (
                        await session.execute(select(LLMEndpoint))
                    ).scalars().all()
                }

            alive_models, alive_seen = rows["Alive (auto)"]
            assert json.loads(alive_models) == ["mock-openai-model"]
            assert alive_seen is not None

            dead_models, dead_seen = rows["Dead (auto)"]
            assert dead_models == '["stale-model"]'
            assert dead_seen is None

            manual_models, manual_seen = rows["Manual"]
            assert manual_models is None
            assert manual_seen is None

            await engine.dispose()

        asyncio.run(run())

    def test_env_flags(self, monkeypatch):
        from server.services import endpoint_discovery_service as svc

        monkeypatch.setenv("LLM_DISCOVERY_ENABLED", "false")
        monkeypatch.setenv("LLM_DISCOVERY_INTERVAL_MINUTES", "abc")
        service = svc.EndpointDiscoveryService()
        assert service.enabled is False
        assert service.interval_minutes == 15  # bad int -> default

        monkeypatch.setenv("LLM_DISCOVERY_ENABLED", "1")
        monkeypatch.setenv("LLM_DISCOVERY_INTERVAL_MINUTES", "5")
        service2 = svc.EndpointDiscoveryService()
        assert service2.enabled is True
        assert service2.interval_minutes == 5
