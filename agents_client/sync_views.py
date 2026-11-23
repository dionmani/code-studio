"""Settings sync endpoints: token management and bearer API (server), connection and orchestration (local copy)."""
from __future__ import annotations

import functools
import hashlib
import secrets
from datetime import timedelta

from django.conf import settings
from django.http import JsonResponse
from django.utils import timezone
from django.views.decorators.csrf import csrf_exempt
from django.views.decorators.http import require_http_methods

from audit.log import record
from core.api import ApiError, api_view, json_body
from vcs.secrets import SealError, seal, unseal

from . import settings_transfer as transfer
from . import sync_client
from .models import SettingsSyncConnection, SettingsSyncToken

TOKEN_PREFIX = "cssync_"
DEFAULT_DAYS, MAX_DAYS = 30, 365


def _digest(raw: str) -> str:
    return hashlib.sha256(raw.encode()).hexdigest()


def _transfer_errors(fn):
    @functools.wraps(fn)
    def wrapper(*args, **kwargs):
        try:
            return fn(*args, **kwargs)
        except transfer.TransferError as exc:
            raise ApiError(str(exc), exc.status)
    return wrapper


# ---- server: tokens (session + CSRF + staff) -----------------------------------------------

def _token_dict(t: SettingsSyncToken) -> dict:
    now = timezone.now()
    return {"id": t.pk, "label": t.label, "hint": t.hint, "can_write": t.can_write,
            "created_at": t.created_at.isoformat(), "expires_at": t.expires_at.isoformat(),
            "revoked": t.revoked_at is not None, "expired": t.expires_at <= now,
            "last_used_at": t.last_used_at.isoformat() if t.last_used_at else None}


@api_view(["GET", "POST"], staff=True)
def tokens(request):
    if request.method == "GET":
        return {"tokens": [_token_dict(t) for t in SettingsSyncToken.objects.filter(owner=request.user)]}
    data = json_body(request)
    days = data.get("days", DEFAULT_DAYS)
    if isinstance(days, bool) or not isinstance(days, int) or not 1 <= days <= MAX_DAYS:
        raise ApiError(f"days must be a whole number from 1 to {MAX_DAYS}")
    if not isinstance(data.get("can_write", False), bool):
        raise ApiError("can_write must be true or false")
    raw = TOKEN_PREFIX + secrets.token_urlsafe(32)
    t = SettingsSyncToken.objects.create(
        owner=request.user, label=str(data.get("label") or "")[:64], digest=_digest(raw), hint=raw[-4:],
        can_write=data.get("can_write", False), expires_at=timezone.now() + timedelta(days=days))
    record(request=request, action="settings.token.create", target=t.label or f"#{t.pk}", can_write=t.can_write)
    return {**_token_dict(t), "token": raw}  # the only time the raw token is shown


@api_view(["DELETE"], staff=True)
def token_detail(request, token_id):
    t = SettingsSyncToken.objects.filter(pk=token_id, owner=request.user).first()
    if t is None:
        raise ApiError("Token not found", 404)
    if t.revoked_at is None:
        t.revoked_at = timezone.now()
        t.save(update_fields=["revoked_at"])
        record(request=request, action="settings.token.revoke", target=t.label or f"#{t.pk}")
    return {"revoked": True}


# ---- server: bearer-only API ----------------------------------------------------------------

def _authenticate(request, need_write: bool) -> SettingsSyncToken:
    auth = request.headers.get("Authorization", "")
    if not auth.lower().startswith("bearer ") or not auth[7:].strip().startswith(TOKEN_PREFIX):
        raise ApiError("A settings-sync token is required", 401)
    t = SettingsSyncToken.objects.select_related("owner").filter(digest=_digest(auth[7:].strip())).first()
    now = timezone.now()
    if (t is None or t.revoked_at is not None or t.expires_at <= now or not t.owner.is_active
            or not t.owner.is_staff or (need_write and not t.can_write)):
        raise ApiError("Token not valid for this request", 403)
    SettingsSyncToken.objects.filter(pk=t.pk).update(last_used_at=now)
    return t


def bearer_view(methods, write=False):
    """Bearer token only: cookies and sessions are ignored, and CSRF does not apply (nothing ambient is trusted)."""
    def decorator(fn):
        @csrf_exempt
        @require_http_methods(list(methods))
        @functools.wraps(fn)
        def wrapper(request, *args, **kwargs):
            try:
                token = _authenticate(request, write)
                return JsonResponse(_transfer_errors(fn)(request, token, *args, **kwargs))
            except ApiError as exc:
                return JsonResponse({"error": str(exc), **exc.extra}, status=exc.status)
        return wrapper
    return decorator


@bearer_view(["GET"])
def remote_snapshot(request, token):
    return transfer.export_settings(token.owner)


@bearer_view(["POST"], write=True)
def remote_preview(request, token):
    data = json_body(request)
    return transfer.preview_transfer(token.owner, data.get("snapshot"), data.get("choices"))


@bearer_view(["POST"], write=True)
def remote_apply(request, token):
    data = json_body(request)
    return transfer.apply_transfer(token.owner, data.get("snapshot"), data.get("choices"), data.get("ticket"))


# ---- local copy: connection and orchestration -----------------------------------------------

def _server_url() -> str:
    cfg = settings.CODE_STUDIO
    if not cfg.get("LOCAL_INSTALL") or not cfg.get("UPDATE_SERVER"):
        raise ApiError("Settings sync is only available on a local copy that has a server configured", 404)
    return cfg["UPDATE_SERVER"].rstrip("/")


def _connection_dict(conn: SettingsSyncConnection | None, server_url: str) -> dict:
    return {"server_url": server_url, "connected": conn is not None and conn.server_url == server_url,
            "needs_reconnect": conn is not None and conn.server_url != server_url,
            "token_hint": conn.token_hint if conn else ""}


@api_view(["GET", "PUT", "DELETE"], staff=True)
def connection(request):
    server_url = _server_url()
    conn = SettingsSyncConnection.objects.filter(user=request.user).first()
    if request.method == "GET":
        return _connection_dict(conn, server_url)
    if request.method == "DELETE":
        if conn:
            conn.delete()
            record(request=request, action="settings.connection.remove", target=server_url)
        return _connection_dict(None, server_url)
    data = json_body(request)
    token = str(data.get("token") or "").strip()
    if not token.startswith(TOKEN_PREFIX) or len(token) > 200:
        raise ApiError("That is not a settings-sync token (it starts with 'cssync_')")
    try:
        sync_client.check_server_url(server_url, data.get("acknowledge_http") is True)
        sync_client.call("GET", server_url, "/api/settings-sync/snapshot", token)  # proves the token works (read)
    except sync_client.SyncClientError as exc:
        raise ApiError(str(exc), exc.status)
    conn, _ = SettingsSyncConnection.objects.update_or_create(
        user=request.user, defaults={"server_url": server_url, "sealed_token": seal(token), "token_hint": token[-4:]})
    record(request=request, action="settings.connection.save", target=server_url)
    return _connection_dict(conn, server_url)


def _remote(request):
    server_url = _server_url()
    conn = SettingsSyncConnection.objects.filter(user=request.user).first()
    if conn is None or conn.server_url != server_url:
        raise ApiError("Connect to the server first (Settings > Server sync)", 409, needs_connection=True)
    try:
        token = unseal(conn.sealed_token)
        sync_client.check_server_url(server_url, True)  # http acknowledged when connecting
    except (SealError, sync_client.SyncClientError):
        raise ApiError("The stored sync token can no longer be used; connect again", 409, needs_connection=True)
    return server_url, token


def _direction(data) -> str:
    if data.get("direction") not in ("pull", "push"):
        raise ApiError("direction must be 'pull' or 'push'")
    return data["direction"]


@api_view(["POST"], staff=True)
@_transfer_errors
def local_preview(request):
    data = json_body(request)
    direction = _direction(data)
    server_url, token = _remote(request)
    try:
        if direction == "pull":
            snapshot = sync_client.call("GET", server_url, "/api/settings-sync/snapshot", token)
            preview = transfer.preview_transfer(request.user, snapshot, data.get("choices"))
        else:
            snapshot = transfer.export_settings(request.user)
            preview = sync_client.call("POST", server_url, "/api/settings-sync/preview", token,
                                       {"snapshot": snapshot, "choices": data.get("choices")})
    except sync_client.SyncClientError as exc:
        raise ApiError(str(exc), exc.status)
    return {"direction": direction, "snapshot": snapshot, "preview": preview}


@api_view(["POST"], staff=True)
@_transfer_errors
def local_apply(request):
    data = json_body(request)
    direction = _direction(data)
    if direction == "pull":
        result = transfer.apply_transfer(request.user, data.get("snapshot"), data.get("choices"), data.get("ticket"))
    else:
        server_url, token = _remote(request)
        try:
            result = sync_client.call("POST", server_url, "/api/settings-sync/apply", token,
                                      {"snapshot": data.get("snapshot"), "choices": data.get("choices"),
                                       "ticket": data.get("ticket")})
        except sync_client.SyncClientError as exc:
            raise ApiError(str(exc), exc.status, uncertain=exc.uncertain)
        record(request=request, action="settings.push", target=server_url)
    return {"direction": direction, "result": result}
