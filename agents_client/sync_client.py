"""Bounded HTTP calls from a local copy to the configured server's settings-sync endpoints.

No redirects are followed, TLS is verified, response size and time are capped, and neither the
token nor the upstream response body ever appears in an error message.
"""
from __future__ import annotations

import json
from urllib.parse import urlsplit

import httpx

MAX_RESPONSE = 2 * 1024 * 1024
TIMEOUT = httpx.Timeout(10.0, connect=5.0)


class SyncClientError(Exception):
    def __init__(self, message: str, status: int = 502, uncertain: bool = False):
        super().__init__(message)
        self.status, self.uncertain = status, uncertain


def check_server_url(url: str, acknowledge_http: bool = False) -> str:
    parts = urlsplit(url or "")
    if parts.scheme not in ("http", "https") or not parts.hostname or parts.username or parts.password \
            or parts.query or parts.fragment or parts.path not in ("", "/"):
        raise SyncClientError("The configured server address is not a plain http(s) address", 400)
    if parts.scheme == "http" and not acknowledge_http:
        raise SyncClientError("This server uses plain HTTP, so the sync token would travel unencrypted. "
                              "Confirm that you trust this network to connect anyway.", 400)
    return f"{parts.scheme}://{parts.netloc}"


def _send(method: str, url: str, token: str, body: dict | None) -> tuple[int, bytes]:
    headers = {"Authorization": f"Bearer {token}", "Accept": "application/json"}
    with httpx.Client(timeout=TIMEOUT, follow_redirects=False) as client:
        with client.stream(method, url, headers=headers, json=body) as resp:
            data = bytearray()
            for chunk in resp.iter_bytes():
                data += chunk
                if len(data) > MAX_RESPONSE:
                    raise SyncClientError("The server's reply was too large", 502)
            return resp.status_code, bytes(data)


def call(method: str, server_url: str, path: str, token: str, body: dict | None = None) -> dict:
    mutating = method.upper() != "GET"
    try:
        status, raw = _send(method, f"{server_url}{path}", token, body)
    except SyncClientError:
        raise
    except httpx.TimeoutException:
        raise SyncClientError("The server did not answer in time" + (
            "; the change may or may not have been applied, so preview again before retrying" if mutating else ""),
            504, uncertain=mutating)
    except httpx.HTTPError as exc:
        raise SyncClientError(f"Could not reach the server ({exc.__class__.__name__})", 502)
    if status in (401, 403):
        raise SyncClientError("The server rejected the sync token (expired, revoked or missing write permission)", 403)
    if status == 404:
        raise SyncClientError("The server does not offer settings sync; update it first", 502)
    if status == 409:
        raise SyncClientError("The server's settings changed since the preview; preview again", 409)
    if 300 <= status < 400:
        raise SyncClientError("The server redirected the request, which is not allowed", 502)
    if status != 200:
        raise SyncClientError(f"The server could not process the request (HTTP {status})", 502 if status >= 500 else 400)
    try:
        data = json.loads(raw.decode("utf-8"))
    except (ValueError, UnicodeDecodeError):
        raise SyncClientError("The server sent an unreadable reply", 502)
    if not isinstance(data, dict):
        raise SyncClientError("The server sent an unreadable reply", 502)
    return data
