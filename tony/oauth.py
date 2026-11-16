"""OAuth2 (with PKCE), API keys and static credentials for connected accounts."""
from __future__ import annotations

import base64
import hashlib
import json
import os
import secrets
from datetime import datetime, timedelta, timezone
from typing import Any

import httpx
from sqlalchemy import select

from .catalog import AppSpec
from .config import settings
from .crypto import decrypt_json, encrypt_json
from .db import session
from .models import AuthSession, ConnectedAccount


class OAuthError(Exception):
    pass


def _b64url(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).rstrip(b"=").decode()


def _client_creds(spec: AppSpec) -> tuple[str, str]:
    """Provider credentials: environment first, then the owner-registered store.

    The store is what makes one-click sign-in possible for users: the owner
    registers an OAuth app once and everyone else just clicks Connect.
    """
    cid = os.getenv(spec.auth.client_id_env or f"{spec.slug.upper()}_CLIENT_ID", "").strip()
    secret = os.getenv(spec.auth.client_secret_env or f"{spec.slug.upper()}_CLIENT_SECRET", "").strip()
    if cid and secret:
        return cid, secret
    stored = stored_provider(spec.slug)
    if stored:
        stored_cid = _real_cred(stored.get("client_id", ""))
        stored_secret = _real_cred(stored.get("client_secret", ""))
        if stored_cid and stored_secret:
            return stored_cid, stored_secret
    # One Google OAuth client covers every Google app, so a single paste on any
    # of those rows unlocks the whole family.
    if spec.slug in GOOGLE_FAMILY:
        for sibling in sorted(GOOGLE_FAMILY - {spec.slug}):
            row = stored_provider(sibling)
            if not row:
                continue
            sib_cid = _real_cred(row.get("client_id", ""))
            sib_secret = _real_cred(row.get("client_secret", ""))
            if sib_cid and sib_secret:
                return sib_cid, sib_secret
    return _real_cred(cid), secret


GOOGLE_FAMILY = {"gmail", "google_drive", "google_calendar", "google_sheets", "youtube", "google"}

PLACEHOLDER_CREDS = {"cid_test", "test", "test_id", "changeme", "your_client_id", "your-client-id",
                     "client_id", "xxx", "todo", "none", "null", "demo"}


def _real_cred(value: str) -> str:
    """Reject placeholder ids so a stale test row can never hijack a real sign-in."""
    v = (value or "").strip()
    if not v or v.lower() in PLACEHOLDER_CREDS or v.lower().startswith("cid_test"):
        return ""
    return v


def stored_provider(app_slug: str) -> dict[str, str]:
    from .models import OAuthProvider

    with session() as s:
        row = s.scalar(select(OAuthProvider).where(OAuthProvider.app_slug == app_slug))
        if row is None:
            return {}
        secret = ""
        if row.secret_enc:
            try:
                secret = decrypt_json(row.secret_enc).get("v", "")
            except Exception:
                secret = ""
        return {"client_id": row.client_id or "", "client_secret": secret}


def save_provider(app_slug: str, client_id: str, client_secret: str, user_id: str = "") -> None:
    """Register (or rotate) the OAuth app used for one-click sign-in."""
    from .models import OAuthProvider

    with session() as s:
        row = s.scalar(select(OAuthProvider).where(OAuthProvider.app_slug == app_slug))
        if row is None:
            row = OAuthProvider(app_slug=app_slug)
            s.add(row)
        row.client_id = (client_id or "").strip()[:400]
        row.secret_enc = encrypt_json({"v": (client_secret or "").strip()[:1200]}) if client_secret else ""
        row.created_by = user_id
        s.flush()


def drop_provider(app_slug: str) -> None:
    from .models import OAuthProvider

    with session() as s:
        row = s.scalar(select(OAuthProvider).where(OAuthProvider.app_slug == app_slug))
        if row is not None:
            s.delete(row)


def provider_ready(slug: str) -> bool:
    from .catalog import catalog

    spec = catalog.get(slug)
    if spec is None:
        return False
    cid, secret = _client_creds(spec)
    return bool(cid and secret)


def _well_known(authorize_url: str) -> str:
    from urllib.parse import urlsplit

    parts = urlsplit(authorize_url)
    return f"{parts.scheme}://{parts.netloc}/.well-known/oauth-authorization-server"


async def dynamic_client(spec: AppSpec, scopes: list[str] | None = None) -> tuple[str, str]:
    """Register a client automatically with providers that support DCR (RFC 7591).

    This is the keyless path: no client id, no secret, no trip to a dashboard.
    Many MCP servers and modern OAuth providers advertise it.
    """
    declared = (getattr(spec.auth, "registration_url", "") or "").strip()
    if declared:
        return await _register_client(spec, declared, scopes)

    url = _well_known(spec.auth.authorize_url or "")
    try:
        meta_resp = await _fetch_meta(url)
    except Exception as exc:
        raise OAuthError(
            f"{spec.name} needs a one-time OAuth app registration. "
            f"Add its client id and secret once in Tony, then users just sign in."
        ) from exc
    if True:  # keep the flow linear after the fetch
        if meta_resp.status_code >= 400:
            raise OAuthError(
                f"{spec.name} needs a one-time OAuth app registration. "
                f"Add its client id and secret in Tony, then users just sign in."
            )
        meta = meta_resp.json()
        reg_endpoint = meta.get("registration_endpoint")
        if not reg_endpoint:
            envs = " and ".join(e for e in (spec.auth.client_id_env, spec.auth.client_secret_env) if e)
            raise OAuthError(
                f"{spec.name} needs its OAuth app credentials added once"
                + (f" ({envs})" if envs else "")
                + ". After that every user just signs in. A personal API token works right now instead.")
        return await _register_client(spec, reg_endpoint, scopes)


async def _auth_method(spec: AppSpec) -> str:
    """Pick a client-auth method the provider advertises.

    Public clients (``none``) are the right choice for first-party MCP servers:
    PKCE protects the exchange and nothing secret is stored. Falls back to the
    confidential methods when the provider requires one.
    """
    try:
        meta = (await _fetch_meta(_well_known(spec.auth.authorize_url or ""))).json()
    except Exception:
        return "client_secret_post"
    supported = [m for m in (meta.get("token_endpoint_auth_methods_supported") or []) if m]
    for preferred in ("none", "client_secret_basic", "client_secret_post"):
        if preferred in supported:
            return preferred
    return "client_secret_post"


async def _register_client(spec: AppSpec, reg_endpoint: str,
                           scopes: list[str] | None = None) -> tuple[str, str]:
    """RFC 7591 registration: ask the provider to register Tony as a client."""
    method = await _auth_method(spec)
    payload: dict[str, Any] = {
        "client_name": "Tony",
        "client_uri": settings.base_url,
        "redirect_uris": [redirect_uri(spec)],
        "grant_types": ["authorization_code", "refresh_token"],
        "response_types": ["code"],
        "token_endpoint_auth_method": method,
    }
    payload.update(getattr(spec.auth, "registration_params", {}) or {})
    use_scopes = scopes or spec.auth.scopes
    if use_scopes and "scope" not in payload:
        payload["scope"] = " ".join(use_scopes)
    reg = await _post_registration(reg_endpoint, payload)
    if reg.status_code >= 400:
        raise OAuthError(f"Automatic client registration failed ({reg.status_code}).")
    try:
        data = reg.json()
    except ValueError:
        raise OAuthError("Automatic client registration returned a non-JSON response.")
    cid = data.get("client_id", "")
    secret = data.get("client_secret", "")
    if not cid:
        raise OAuthError("The provider accepted registration but returned no client id.")
    save_provider(spec.slug, cid, secret)
    return cid, secret


def is_configured(spec: AppSpec) -> bool:
    if spec.auth.type == "none":
        return True
    if spec.auth.static_env:
        return bool(os.getenv(spec.auth.static_env, "").strip())
    if spec.auth.type == "oauth2":
        cid, secret = _client_creds(spec)
        return bool(cid and secret)
    # api_key / bearer / basic accounts are connectable with a key the user pastes
    return spec.auth.type in {"api_key", "bearer", "basic", "custom"}


def public_base(request: Any = None) -> str:
    """The public origin callbacks must come back to.

    TONY_BASE_URL wins when it is set. Otherwise derive it from the request
    itself: behind a proxy that is the only way to know the real scheme and
    host, and hardcoding localhost means every provider rejects the callback
    with redirect_uri_mismatch.
    """
    configured = (os.getenv("TONY_BASE_URL", "") or "").strip().rstrip("/")
    if configured:
        return configured
    if request is not None:
        try:
            proto = (request.headers.get("x-forwarded-proto") or "").split(",")[0].strip()
            host = (request.headers.get("x-forwarded-host") or "").split(",")[0].strip() \
                or request.headers.get("host", "")
            if host:
                scheme = proto or request.url.scheme or "https"
                local = host.split(":")[0] in {"localhost", "127.0.0.1", "0.0.0.0"}
                if not local and scheme == "http":
                    scheme = "https"      # a provider will not accept an http callback
                return f"{scheme}://{host}"
        except Exception:
            pass
    return settings.base_url


def redirect_uri(spec: AppSpec, request: Any = None) -> str:
    """Exact callback URL. The value sent to the provider and the value used at
    token exchange must be byte-identical, so it is stored with the session."""
    return f"{public_base(request)}/oauth/callback"


async def start_oauth(workspace_id: str, entity_id: str, spec: AppSpec, redirect_after: str = "/app",
                      new_account: bool = False, request: Any = None) -> tuple[str, str]:
    """Create an auth session and return (session_id, authorization_url)."""
    cid, _secret = _client_creds(spec)
    if cid and not _secret:
        # An id with no secret starts a sign-in that the provider then refuses at the token step,
        # which looks like a dead button. Refuse early and honestly instead.
        raise OAuthError(
            f"{spec.name} has a client id but no client secret on this server, so sign-in cannot finish. "
            "Add the secret once under One-time setup, or connect with a personal token.")
    if not cid:
        cid, _secret = await dynamic_client(spec)
    if not cid:
        raise OAuthError(f"{spec.name} is not ready for one-click sign-in yet.")
    callback = redirect_uri(spec, request)
    state = secrets.token_urlsafe(24)
    verifier = secrets.token_urlsafe(48) if spec.auth.pkce else ""
    with session() as s:
        row = AuthSession(
            state=state,
            workspace_id=workspace_id,
            entity_id=entity_id,
            app_slug=spec.slug,
            code_verifier=verifier,
            redirect_after=redirect_after or "/app",
            new_account=bool(new_account),
            redirect_uri=callback,
        )
        s.add(row)
        s.flush()
        session_id = row.id

    params = {
        "client_id": cid,
        "redirect_uri": callback,
        "response_type": "code",
        "state": state,
        "scope": " ".join(spec.auth.scopes),
        **(spec.auth.authorize_params or {}),
    }
    if spec.auth.pkce:
        challenge = _b64url(hashlib.sha256(verifier.encode()).digest())
        params.update({"code_challenge": challenge, "code_challenge_method": "S256"})
    # Proper percent-encoding. The old join pasted values in raw, so a scope list
    # ("a b c") produced literal spaces and an unencoded redirect_uri — invalid
    # URLs that stricter providers simply refuse.
    from urllib.parse import urlencode

    query = urlencode({k: v for k, v in params.items() if v not in (None, "")})
    authorize_url = f"{spec.auth.authorize_url}?{query}"
    return session_id, authorize_url


async def complete_oauth(state: str, code: str, request: Any = None) -> ConnectedAccount:
    from .catalog import catalog

    with session() as s:
        pending = s.scalar(select(AuthSession).where(AuthSession.state == state))
        if pending is None or pending.consumed:
            raise OAuthError("This authorization link is invalid or has already been used.")
        if datetime.now(timezone.utc) - pending.created_at.replace(tzinfo=pending.created_at.tzinfo or timezone.utc) > timedelta(minutes=20):
            raise OAuthError("This authorization link expired. Start the connection again.")
        spec = catalog.get(pending.app_slug)
        if spec is None:
            raise OAuthError("Unknown app in this authorization session.")
        cid, secret = _client_creds(spec)
        callback = (getattr(pending, "redirect_uri", "") or "").strip() or redirect_uri(spec, request)
        payload = {
            "grant_type": "authorization_code",
            "code": code,
            "redirect_uri": callback,
            "client_id": cid,
            **(spec.auth.token_params or {}),
        }
        if secret:
            payload["client_secret"] = secret
        if pending.code_verifier:
            payload["code_verifier"] = pending.code_verifier
        headers = {"Accept": "application/json"}
        async with httpx.AsyncClient(timeout=25) as client:
            resp = await client.post(spec.auth.token_url, data=payload, headers=headers)
            if resp.status_code in {400, 401} and secret:
                # Provider wants HTTP Basic instead of body credentials.
                resp = await client.post(spec.auth.token_url, data=payload,
                                         headers=headers, auth=(cid, secret))
        if resp.status_code >= 400:
            raise OAuthError(f"Token exchange failed ({resp.status_code}): {resp.text[:200]}")
        try:
            token_data = resp.json()
        except ValueError:
            from urllib.parse import parse_qs
            token_data = {k: v[0] for k, v in parse_qs(resp.text).items()}
        if "access_token" not in token_data:
            raise OAuthError(f"Provider did not return an access token: {str(token_data)[:200]}")

        creds = {
            "access_token": token_data.get("access_token"),
            "refresh_token": token_data.get("refresh_token", ""),
            "token_type": token_data.get("token_type", "Bearer"),
            "scope": token_data.get("scope", " ".join(spec.auth.scopes)),
            "raw": {k: v for k, v in token_data.items() if isinstance(v, (str, int, float))},
        }
        expires_at = None
        if token_data.get("expires_in"):
            expires_at = datetime.now(timezone.utc) + timedelta(seconds=int(token_data["expires_in"]) - 30)

        stmt = select(ConnectedAccount).where(
            ConnectedAccount.workspace_id == pending.workspace_id,
            ConnectedAccount.entity_id == pending.entity_id,
            ConnectedAccount.app_slug == spec.slug,
        ).order_by(ConnectedAccount.created_at.asc())
        account = None if getattr(pending, "new_account", False) else s.scalars(stmt).first()
        if account is None:
            account = ConnectedAccount(
                workspace_id=pending.workspace_id,
                entity_id=pending.entity_id,
                app_slug=spec.slug,
            )
            s.add(account)
        account.auth_type = spec.auth.type
        account.status = "active"
        account.credentials_enc = encrypt_json(creds)
        account.scopes = str(creds["scope"] or "")
        account.expires_at = expires_at
        account.label = ""
        pending.consumed = True
        s.flush()
        account._redirect_after = pending.redirect_after or "/app"
        s.flush()
        who = await fetch_identity(spec, creds)
        set_account_meta(account, identity=who.get("identity", ""), name=who.get("name", ""),
                         connected_via="oauth2", provider=spec.slug)
        account.label = (who.get("identity") or who.get("name") or spec.name)[:160]
        s.flush()
        audit(account.workspace_id, account.entity_id, account.app_slug, "connect",
              account.id, account.label, " ".join(creds.get("scope", "").split())[:300])
        return account


def store_api_key(workspace_id: str, entity_id: str, spec: AppSpec, values: dict[str, Any], label: str = "") -> ConnectedAccount:
    """Store user-pasted credentials for api_key / bearer / basic apps."""
    with session() as s:
        account = s.scalar(
            select(ConnectedAccount).where(
                ConnectedAccount.workspace_id == workspace_id,
                ConnectedAccount.entity_id == entity_id,
                ConnectedAccount.app_slug == spec.slug,
            )
        )
        if account is None:
            account = ConnectedAccount(workspace_id=workspace_id, entity_id=entity_id, app_slug=spec.slug)
            s.add(account)
        account.auth_type = spec.auth.type
        account.status = "active"
        account.credentials_enc = encrypt_json(values)
        account.label = label or "api key"
        account.scopes = ""
        s.flush()
        return account


def credentials_for(workspace_id: str, entity_id: str, spec: AppSpec,
                    account_id: str = "") -> dict[str, Any] | None:
    import os as _os

    with session() as s:
        stmt = select(ConnectedAccount).where(
            ConnectedAccount.workspace_id == workspace_id,
            ConnectedAccount.entity_id == entity_id,
            ConnectedAccount.app_slug == spec.slug,
            ConnectedAccount.status == "active",
        )
        if account_id:
            stmt = stmt.where(ConnectedAccount.id == account_id)
        account = s.scalars(stmt.order_by(ConnectedAccount.created_at.asc())).first()
        if account is None:
            if spec.auth.static_env:
                val = _os.getenv(spec.auth.static_env, "").strip()
                if val:
                    return {"api_key": val, "token": val, "access_token": val}
            return None
        try:
            return decrypt_json(account.credentials_enc)
        except ValueError:
            return None


async def refresh_if_needed(account: ConnectedAccount, spec: AppSpec) -> None:
    """Refresh an about-to-expire access token, and be honest about why it failed.

    Three outcomes, not two:
      * success            -> active
      * the provider said no (invalid_grant / revoked / 401) -> needs_reauth
      * we could not ask (network, 5xx, timeout) -> stay active, record it

    Before this, a five-second provider outage wrote "expired" onto a perfectly
    good connection and the user was told to reconnect for nothing.
    """
    if not account.expires_at:
        return
    expires = account.expires_at
    if expires.tzinfo is None:
        expires = expires.replace(tzinfo=timezone.utc)
    if expires - datetime.now(timezone.utc) > timedelta(seconds=60):
        return
    creds = decrypt_json(account.credentials_enc)
    refresh = creds.get("refresh_token")
    if not refresh or not spec.auth.token_url:
        account.status = "needs_reauth"
        account.last_error = ("This connection has no refresh token. It was authorised without "
                              "offline access, so it dies when the first token expires. Reconnect it.")
        return
    cid, secret = _client_creds(spec)
    payload = {
        "grant_type": "refresh_token",
        "refresh_token": refresh,
        "client_id": cid,
        "client_secret": secret,
    }
    try:
        async with httpx.AsyncClient(timeout=25) as client:
            resp = await client.post(spec.auth.token_url, data=payload,
                                     headers={"Accept": "application/json"})
    except Exception as exc:                      # DNS, TLS, timeout: our problem, not theirs
        account.last_error = f"Could not reach the token endpoint ({type(exc).__name__}). Will retry."
        set_account_meta(account, last_refresh_attempt=datetime.now(timezone.utc).isoformat())
        return                                    # status untouched: the connection is still good

    if resp.status_code >= 500 or resp.status_code == 429:
        account.last_error = f"Provider was unavailable (HTTP {resp.status_code}). Will retry."
        set_account_meta(account, last_refresh_attempt=datetime.now(timezone.utc).isoformat())
        return

    if resp.status_code >= 400:
        # A real answer: the grant is gone and only the user can fix it.
        body = (resp.text or "")[:200]
        revoked = resp.status_code in {400, 401, 403}
        account.status = "needs_reauth" if revoked else "expired"
        account.last_error = f"Refresh refused (HTTP {resp.status_code}): {body}"
        audit(account.workspace_id, account.entity_id, account.app_slug, "refresh_failed",
              account.id, account_meta(account).get("identity", ""), account.last_error[:300])
        return

    try:
        token_data = resp.json()
    except ValueError:
        account.last_error = "Token endpoint returned a non-JSON body."
        return
    if not token_data.get("access_token"):
        account.last_error = f"Token endpoint returned no access token: {str(token_data)[:150]}"
        return

    creds["access_token"] = token_data["access_token"]
    # Providers rotate refresh tokens; keeping the old one burns the connection
    # on the next refresh.
    if token_data.get("refresh_token"):
        creds["refresh_token"] = token_data["refresh_token"]
    account.credentials_enc = encrypt_json(creds)
    account.status = "active"
    account.last_error = ""
    set_account_meta(account, refreshed_at=datetime.now(timezone.utc).isoformat())
    audit(account.workspace_id, account.entity_id, account.app_slug, "refresh", account.id,
          account_meta(account).get("identity", ""), "access token refreshed")
    if token_data.get("expires_in"):
        account.expires_at = datetime.now(timezone.utc) + timedelta(seconds=int(token_data["expires_in"]) - 30)


# ── identity, audit, revocation ───────────────────────────────────────────────
def _dig(data: Any, path: str) -> Any:
    cur = data
    for part in path.split("."):
        if isinstance(cur, dict):
            cur = cur.get(part)
        elif isinstance(cur, list) and part.isdigit() and int(part) < len(cur):
            cur = cur[int(part)]
        else:
            return None
        if cur in (None, ""):
            return None
    return cur


async def fetch_identity(spec: AppSpec, creds: dict[str, Any]) -> dict[str, str]:
    """Ask the provider who just signed in, so the dashboard shows a real account.

    Failures are never fatal: a connection without a label still works, it just
    reads "Connected" instead of "user@company.com".
    """
    from . import provider_registry as managed

    provider = managed.provider_for(spec.slug)
    if provider is None or not provider.identity_url:
        return {}
    token = creds.get("access_token") or creds.get("api_key") or ""
    if not token:
        return {}
    url = provider.identity_url
    if "{token}" in url:
        url = url.replace("{token}", token)
    headers = {"Authorization": f"Bearer {token}", "Accept": "application/json"}
    if spec.slug.startswith("notion"):
        headers["Notion-Version"] = "2022-06-28"
    try:
        async with httpx.AsyncClient(timeout=12) as client:
            if provider.identity_method == "POST":
                resp = await client.post(url, headers=headers, json={})
            else:
                resp = await client.get(url, headers=headers)
        if resp.status_code >= 400:
            return {}
        data = resp.json()
    except Exception:  # noqa: BLE001 - identity is decoration, never a blocker
        return {}
    out: dict[str, str] = {}
    for path in provider.identity_json:
        val = _dig(data, path)
        if isinstance(val, str) and val.strip():
            out["identity"] = val.strip()[:200]
            break
    name = _dig(data, "name") or _dig(data, "display_name") or _dig(data, "bot.owner.user.name")
    if isinstance(name, str) and name.strip():
        out["name"] = name.strip()[:200]
    if isinstance(data, dict):
        out["raw"] = json.dumps({k: v for k, v in data.items()
                                 if isinstance(v, (str, int, float, bool))})[:800]
    return out


def audit(workspace_id: str, entity_id: str, app_slug: str, kind: str,
          account_id: str = "", identity: str = "", detail: str = "") -> None:
    """Record an authentication event. Never stores credential material."""
    from .models import ConnectionEvent

    try:
        with session() as s:
            s.add(ConnectionEvent(workspace_id=workspace_id, entity_id=entity_id or "",
                                  app_slug=app_slug, account_id=account_id or "",
                                  kind=kind, identity=(identity or "")[:200],
                                  detail=(detail or "")[:400]))
    except Exception:  # noqa: BLE001 - auditing must never break a sign-in
        pass


def account_meta(account: ConnectedAccount) -> dict[str, Any]:
    try:
        return json.loads(account.meta_json or "{}")
    except Exception:  # noqa: BLE001
        return {}


def set_account_meta(account: ConnectedAccount, **values: Any) -> None:
    meta = account_meta(account)
    meta.update({k: v for k, v in values.items() if v is not None})
    account.meta_json = json.dumps(meta, default=str)[:4000]


async def revoke_remote(spec: AppSpec, creds: dict[str, Any]) -> bool:
    """Tell the provider to invalidate the token. Best effort, never raises."""
    from . import provider_registry as managed

    provider = managed.provider_for(spec.slug)
    if provider is None or not provider.revoke_url:
        return False
    token = creds.get("refresh_token") or creds.get("access_token") or ""
    if not token:
        return False
    cid, secret = _client_creds(spec)
    url = provider.revoke_url.replace("{client_id}", cid)
    try:
        async with httpx.AsyncClient(timeout=12) as client:
            if provider.revoke_mode == "basic":
                resp = await client.delete(url, auth=httpx.BasicAuth(cid, secret),
                                           json={"access_token": token})
            elif provider.revoke_mode == "bearer":
                resp = await client.post(url, headers={"Authorization": f"Bearer {token}"})
            elif provider.revoke_mode == "json":
                resp = await client.post(url, json={"token": token, "client_id": cid,
                                                    "client_secret": secret})
            else:
                resp = await client.post(url, params={"token": token},
                                         headers={"Content-Type": "application/x-www-form-urlencoded"})
        return resp.status_code < 400
    except Exception:  # noqa: BLE001
        return False


async def disconnect(account: ConnectedAccount, spec: AppSpec | None = None) -> dict[str, Any]:
    """Revoke at the provider, then forget the local credentials."""
    from .catalog import catalog as _catalog

    spec = spec or _catalog.get(account.app_slug)
    creds: dict[str, Any] = {}
    if account.credentials_enc:
        try:
            creds = decrypt_json(account.credentials_enc)
        except ValueError:
            creds = {}
    revoked = await revoke_remote(spec, creds) if spec else False
    with session() as s:
        row = s.get(ConnectedAccount, account.id)
        if row is not None:
            row.status = "revoked"
            row.credentials_enc = ""
            row.scopes = ""
            row.expires_at = None
            set_account_meta(row, revoked_remote=revoked)
            s.flush()
            audit(row.workspace_id, row.entity_id, row.app_slug, "revoke", row.id,
                  account_meta(row).get("identity", ""),
                  "revoked at provider" if revoked else "removed locally")
    return {"ok": True, "revoked_remote": revoked}


def purge(account_id: str) -> None:
    """Hard delete after revocation (used by the dashboard's remove action)."""
    with session() as s:
        row = s.get(ConnectedAccount, account_id)
        if row is not None:
            s.delete(row)


def public_redact(account: ConnectedAccount) -> dict[str, Any]:
    meta = account_meta(account)
    return {
        "id": account.id,
        "app": account.app_slug,
        "entity_id": account.entity_id,
        "status": account.status,
        "auth_type": account.auth_type,
        "label": account.label,
        "identity": meta.get("identity", "") or account.label,
        "display_name": meta.get("name", ""),
        "is_default": bool(meta.get("is_default")),
        "revoked_remote": meta.get("revoked_remote"),
        "scopes": account.scopes.split() if account.scopes else [],
        "created_at": account.created_at.isoformat() if account.created_at else None,
        "updated_at": account.updated_at.isoformat() if account.updated_at else None,
        "expires_at": account.expires_at.isoformat() if account.expires_at else None,
        "base_url": _safe_base_url(account),
    }


def _safe_base_url(account: ConnectedAccount) -> str:
    """Expose the user-supplied API host, never the secret material."""
    if not account.credentials_enc:
        return ""
    try:
        creds = decrypt_json(account.credentials_enc)
    except Exception:
        return ""
    value = creds.get("base_url") if isinstance(creds, dict) else None
    return str(value)[:300] if value else ""


async def _fetch_meta(url: str) -> httpx.Response:
    async with httpx.AsyncClient(timeout=8, follow_redirects=True) as client:
        return await client.get(url)


async def _post_registration(url: str, payload: dict[str, Any]) -> httpx.Response:
    async with httpx.AsyncClient(timeout=15) as client:
        return await client.post(url, json=payload)
