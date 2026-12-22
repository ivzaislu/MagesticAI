"""Tests for the TRUST_LOCALHOST auth option (local single-user installs).

When ``APP_TRUST_LOCALHOST=true`` the server skips token authentication for
requests whose *direct peer* is the loopback interface, so a browser on the
same machine (e.g. a local Windows install) does not need the API token.
Remote clients must still authenticate.
"""

import asyncio
import sys
from pathlib import Path

import pytest

# Add web-server to path so we can import server modules
sys.path.insert(0, str(Path(__file__).parent.parent / "apps" / "web-server"))

from server.auth import (
    TokenAuthMiddleware,
    WebSocketAuthError,
    _is_trusted_localhost,
    authenticate_websocket,
    verify_websocket_token,
)


class _FakeSettings:
    def __init__(self, trust_localhost: bool, disable_auth: bool = False):
        self.TRUST_LOCALHOST = trust_localhost
        self.DISABLE_AUTH = disable_auth
        self.API_TOKEN = "secret-token"


@pytest.fixture()
def patch_settings(monkeypatch):
    """Patch server.auth.get_settings for the duration of one test."""
    import server.auth as auth_module

    def _apply(settings_obj):
        monkeypatch.setattr(auth_module, "get_settings", lambda: settings_obj)

    return _apply


def _make_request(client_host, path="/api/projects"):
    from starlette.requests import Request

    scope = {
        "type": "http",
        "http_version": "1.1",
        "method": "GET",
        "path": path,
        "raw_path": path.encode(),
        "query_string": b"",
        "headers": [],
        "client": (client_host, 54321) if client_host else None,
        "scheme": "http",
        "server": ("127.0.0.1", 3101),
    }
    return Request(scope)


class _FakeWebSocket:
    def __init__(self, client_host, query_params=None, headers=None):
        self.client = type("C", (), {"host": client_host})()
        self.query_params = query_params or {}
        self.headers = headers or {}
        self.closed_with = None

    async def close(self, code=1000, reason=None):
        self.closed_with = (code, reason)


async def _noop_next(request):
    from starlette.responses import PlainTextResponse

    return PlainTextResponse("ok")


# --- helper -----------------------------------------------------------------


class TestIsTrustedLocalhost:
    def test_loopback_with_flag_on(self):
        s = _FakeSettings(trust_localhost=True)
        assert _is_trusted_localhost(s, "127.0.0.1")
        assert _is_trusted_localhost(s, "::1")

    def test_loopback_with_flag_off(self):
        s = _FakeSettings(trust_localhost=False)
        assert not _is_trusted_localhost(s, "127.0.0.1")

    def test_remote_or_missing_client_with_flag_on(self):
        s = _FakeSettings(trust_localhost=True)
        assert not _is_trusted_localhost(s, "192.168.0.50")
        assert not _is_trusted_localhost(s, None)


# --- HTTP middleware ---------------------------------------------------------


class TestMiddlewareLocalhostTrust:
    def test_loopback_allowed_without_token(self, patch_settings):
        patch_settings(_FakeSettings(trust_localhost=True))
        mw = TokenAuthMiddleware(_noop_next)
        resp = asyncio.run(mw.dispatch(_make_request("127.0.0.1"), _noop_next))
        assert resp.status_code == 200

    def test_remote_still_requires_token(self, patch_settings):
        patch_settings(_FakeSettings(trust_localhost=True))

        async def call_next(request):  # pragma: no cover
            raise AssertionError("call_next must not run for unauthenticated remote")

        mw = TokenAuthMiddleware(call_next)
        resp = asyncio.run(mw.dispatch(_make_request("192.168.0.50"), call_next))
        assert getattr(resp, "status_code", None) == 401

    def test_flag_off_loopback_requires_token(self, patch_settings):
        patch_settings(_FakeSettings(trust_localhost=False))

        async def call_next(request):  # pragma: no cover
            raise AssertionError("call_next must not run without a token")

        mw = TokenAuthMiddleware(call_next)
        resp = asyncio.run(mw.dispatch(_make_request("127.0.0.1"), call_next))
        assert getattr(resp, "status_code", None) == 401


# --- WebSocket ---------------------------------------------------------------


class TestWebsocketLocalhostTrust:
    def test_verify_ws_loopback_trusted(self, patch_settings):
        patch_settings(_FakeSettings(trust_localhost=True))
        ws = _FakeWebSocket("127.0.0.1")
        assert asyncio.run(verify_websocket_token(ws)) is True
        assert ws.closed_with is None

    def test_verify_ws_remote_rejected(self, patch_settings):
        patch_settings(_FakeSettings(trust_localhost=True))
        ws = _FakeWebSocket("192.168.0.50")
        assert asyncio.run(verify_websocket_token(ws)) is False
        assert ws.closed_with is not None

    def test_authenticate_ws_loopback_returns_none(self, patch_settings):
        patch_settings(_FakeSettings(trust_localhost=True))
        ws = _FakeWebSocket("::1")
        assert asyncio.run(authenticate_websocket(ws)) is None

    def test_authenticate_ws_remote_raises(self, patch_settings):
        patch_settings(_FakeSettings(trust_localhost=True))
        ws = _FakeWebSocket("10.1.2.3")
        with pytest.raises(WebSocketAuthError):
            asyncio.run(authenticate_websocket(ws))
