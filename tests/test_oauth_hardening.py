"""OAuth: the callback the provider sees, and honest refresh outcomes."""
import os
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

import httpx
import pytest

from tony import oauth
from tony.catalog import catalog
from tony.crypto import encrypt_json
from tony.db import SessionLocal, init_db
from tony.models import AuthSession, ConnectedAccount, Workspace


# ── the callback ─────────────────────────────────────────────────────────────

def _req(host="tony-7su0.onrender.com", proto="https", scheme="http"):
    return SimpleNamespace(
        headers={"host": host, "x-forwarded-proto": proto, "x-forwarded-host": host},
        url=SimpleNamespace(scheme=scheme),
    )


def test_callback_uses_the_live_host_not_localhost(monkeypatch):
    monkeypatch.delenv("TONY_BASE_URL", raising=False)
    got = oauth.redirect_uri(catalog.get("gmail"), _req())
    assert got == "https://tony-7su0.onrender.com/oauth/callback"
    assert "localhost" not in got


def test_http_behind_a_proxy_is_upgraded_to_https(monkeypatch):
    monkeypatch.delenv("TONY_BASE_URL", raising=False)
    got = oauth.redirect_uri(catalog.get("gmail"), _req(proto="http", scheme="http"))
    assert got.startswith("https://"), got


def test_explicit_base_url_still_wins(monkeypatch):
    monkeypatch.setenv("TONY_BASE_URL", "https://tony.example.com")
    assert oauth.redirect_uri(catalog.get("gmail"), _req()) == "https://tony.example.com/oauth/callback"


def test_local_development_keeps_http(monkeypatch):
    monkeypatch.delenv("TONY_BASE_URL", raising=False)
    got = oauth.redirect_uri(catalog.get("gmail"), _req(host="localhost:8000", scheme="http", proto=""))
    assert got == "http://localhost:8000/oauth/callback"


def test_the_session_pins_the_callback(monkeypatch):
    """Google compares the callback at authorize time and at token time. They
    must be the same string, so the session stores the one it used."""
    monkeypatch.delenv("TONY_BASE_URL", raising=False)
    init_db()
    with SessionLocal() as s:
        ws = Workspace(name="cb")
        s.add(ws)
        s.commit()
        ws_id = ws.id

    # A stand-in client so the test exercises the callback, not credential setup.
    monkeypatch.setattr(oauth, "_client_creds", lambda spec: ("cid.apps.googleusercontent.com", "secret"))
    import asyncio
    sid, url = asyncio.run(oauth.start_oauth(ws_id, "default", catalog.get("gmail"), request=_req()))
    from urllib.parse import parse_qs, urlparse
    q = parse_qs(urlparse(url).query)
    assert q["redirect_uri"][0] == "https://tony-7su0.onrender.com/oauth/callback"
    assert " " not in url, "an unencoded scope list produces an invalid URL"
    with SessionLocal() as s:
        row = s.query(AuthSession).filter(AuthSession.id == sid).first()
        assert row.redirect_uri == "https://tony-7su0.onrender.com/oauth/callback"


# ── refresh outcomes ────────────────────────────────────────────────────────

def _account(seconds=30, refresh="rt"):
    init_db()
    with SessionLocal() as s:
        ws = Workspace(name="rf")
        s.add(ws)
        s.commit()
        acc = ConnectedAccount(
            workspace_id=ws.id, entity_id="default", app_slug="gmail", auth_type="oauth2",
            status="active", credentials_enc=encrypt_json({"access_token": "old", "refresh_token": refresh}),
            # inside the 60-second refresh window, so refresh actually runs
            expires_at=datetime.now(timezone.utc) + timedelta(seconds=seconds),
        )
        s.add(acc)
        s.commit()
        return acc.id


def _refresh(account_id):
    import asyncio
    with SessionLocal() as s:
        acc = s.query(ConnectedAccount).filter(ConnectedAccount.id == account_id).first()
        asyncio.run(oauth.refresh_if_needed(acc, catalog.get("gmail")))
        s.commit()
    with SessionLocal() as s:
        a = s.query(ConnectedAccount).filter(ConnectedAccount.id == account_id).first()
        return a.status, a.last_error


def test_a_provider_outage_does_not_kill_a_good_connection(monkeypatch):
    acc = _account()

    async def boom(*a, **k):
        raise httpx.ConnectError("dns is down")

    monkeypatch.setattr(oauth.httpx, "AsyncClient", lambda *a, **k: SimpleNamespace(
        __aenter__=lambda self: _raise_ctx(boom), __aexit__=lambda *x: None))
    status, err = _refresh(acc)
    assert status == "active", "a network blip must not force a reconnect"
    assert "Could not reach" in err


def test_a_5xx_is_also_retried():
    acc = _account()
    import asyncio
    orig = httpx.AsyncClient

    class FakeClient:
        def __init__(self, *a, **k): pass
        async def __aenter__(self): return self
        async def __aexit__(self, *x): return False
        async def post(self, *a, **k):
            return httpx.Response(503, request=httpx.Request("POST", "https://x"))

    oauth.httpx.AsyncClient = FakeClient
    try:
        status, err = _refresh(acc)
    finally:
        oauth.httpx.AsyncClient = orig
    assert status == "active"
    assert "unavailable" in err


def test_a_revoked_grant_asks_the_user_to_reconnect():
    acc = _account()
    orig = httpx.AsyncClient

    class FakeClient:
        def __init__(self, *a, **k): pass
        async def __aenter__(self): return self
        async def __aexit__(self, *x): return False
        async def post(self, *a, **k):
            return httpx.Response(400, request=httpx.Request("POST", "https://x"),
                                  json={"error": "invalid_grant"})

    oauth.httpx.AsyncClient = FakeClient
    try:
        status, err = _refresh(acc)
    finally:
        oauth.httpx.AsyncClient = orig
    assert status == "needs_reauth"
    assert "invalid_grant" in err


def test_a_rotated_refresh_token_is_stored():
    acc = _account()
    orig = httpx.AsyncClient

    class FakeClient:
        def __init__(self, *a, **k): pass
        async def __aenter__(self): return self
        async def __aexit__(self, *x): return False
        async def post(self, *a, **k):
            return httpx.Response(200, request=httpx.Request("POST", "https://x"),
                                  json={"access_token": "new", "refresh_token": "rt2", "expires_in": 3600})

    oauth.httpx.AsyncClient = FakeClient
    try:
        status, err = _refresh(acc)
    finally:
        oauth.httpx.AsyncClient = orig
    assert status == "active" and err == ""
    from tony.crypto import decrypt_json
    with SessionLocal() as s:
        a = s.query(ConnectedAccount).filter(ConnectedAccount.id == acc).first()
        creds = decrypt_json(a.credentials_enc)
    assert creds["refresh_token"] == "rt2", "a rotated refresh token must replace the old one"
    assert creds["access_token"] == "new"


def test_no_refresh_token_says_why():
    acc = _account(refresh="")
    status, err = _refresh(acc)
    assert status == "needs_reauth"
    assert "offline" in err.lower()


def _raise_ctx(fn):
    class Ctx:
        async def post(self, *a, **k):
            return await fn()
    return Ctx()
