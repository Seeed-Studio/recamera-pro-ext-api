"""Scoped per-app token auth and allowlisted local device API gateway.

Replaces raw localhost-bypass calls to ``entry.cgi`` with explicit,
manifest-declared ``permissions.device_api`` scopes enforced per request:

  * Each running app that declares ``permissions.device_api`` receives an
    ephemeral ``RECAMERA_APP_TOKEN`` bound to ``(app_id, generation, scopes)``.
  * Stopping, restarting, or uninstalling revokes the token immediately.
  * Every route in ``GATEWAY_ROUTES`` maps to one explicit scope and one fixed
    loopback upstream path — arbitrary URL forwarding is impossible.
"""
from __future__ import annotations

import hmac
import http.client
import json
import secrets
import socket
import threading
import time
from dataclasses import dataclass
from typing import Any, Mapping, Optional

GATEWAY_TIMEOUT_SEC = 10.0
MAX_GATEWAY_REQUEST_BYTES = 2 * 1024 * 1024
MAX_GATEWAY_RESPONSE_BYTES = 8 * 1024 * 1024

DEVICE_API_SCOPES = frozenset((
    "device.info.read",
    "camera.snapshot.read",
    "camera.settings.read",
    "camera.settings.write",
    "storage.read",
    "recordings.read",
    "events.read",
    "gpio.read",
    "gpio.write",
    "audio.play",
))


class DeviceGatewayError(RuntimeError):
    def __init__(self, status: int, code: str, message: str):
        super().__init__(message)
        self.status = int(status)
        self.code = code


@dataclass(frozen=True)
class TokenRecord:
    token: str
    app_id: str
    generation: int
    scopes: frozenset[str]
    issued_at: float


class TokenStore:
    """Thread-safe ephemeral per-app bearer token registry."""

    def __init__(self) -> None:
        self._lock = threading.RLock()
        self._by_app: dict[str, TokenRecord] = {}

    def issue(self, app_id: str, scopes: Any, *, generation: int = 0) -> str:
        clean = frozenset(
            s for s in (scopes or ())
            if isinstance(s, str) and s in DEVICE_API_SCOPES
        )
        token = secrets.token_urlsafe(32)
        record = TokenRecord(
            token=token,
            app_id=app_id,
            generation=int(generation),
            scopes=clean,
            issued_at=time.time(),
        )
        with self._lock:
            self._by_app[app_id] = record
        return token

    def revoke(self, app_id: str) -> None:
        with self._lock:
            self._by_app.pop(app_id, None)

    def authenticate(self, authorization_header: Optional[str]) -> TokenRecord:
        raw = str(authorization_header or "").strip()
        if not raw.lower().startswith("bearer "):
            raise DeviceGatewayError(401, "unauthorized", "missing Bearer app token")
        supplied = raw[7:].strip()
        if not supplied:
            raise DeviceGatewayError(401, "unauthorized", "empty Bearer app token")
        with self._lock:
            records = list(self._by_app.values())
        matched: Optional[TokenRecord] = None
        for rec in records:
            if hmac.compare_digest(rec.token, supplied):
                matched = rec
        if matched is None:
            raise DeviceGatewayError(401, "unauthorized", "invalid or revoked app token")
        return matched


_DEFAULT_STORE = TokenStore()


def default_store() -> TokenStore:
    return _DEFAULT_STORE


# Fixed allowlist: (HTTP method, gateway sub-route) -> (required scope, port, upstream path)
GATEWAY_ROUTES: dict[tuple[str, str], tuple[str, int, str]] = {
    ("GET", "device/info"): ("device.info.read", 80, "/cgi-bin/entry.cgi/system/device-info"),
    ("GET", "camera/snapshot"): ("camera.snapshot.read", 1984, "/api/frame.jpeg?src=sub"),
    ("GET", "camera/settings"): ("camera.settings.read", 80, "/cgi-bin/entry.cgi/video/0"),
    ("PUT", "camera/settings"): ("camera.settings.write", 80, "/cgi-bin/entry.cgi/video/0"),
    ("GET", "storage/status"): ("storage.read", 80, "/cgi-bin/entry.cgi/storage/status"),
    ("GET", "recordings"): ("recordings.read", 80, "/cgi-bin/entry.cgi/storage/search"),
    ("GET", "events"): ("events.read", 80, "/cgi-bin/entry.cgi/event/triggers"),
    ("GET", "gpio"): ("gpio.read", 80, "/cgi-bin/entry.cgi/peripherals/gpio"),
    ("PUT", "gpio"): ("gpio.write", 80, "/cgi-bin/entry.cgi/peripherals/gpio"),
    ("POST", "audio/play"): ("audio.play", 80, "/cgi-bin/entry.cgi/audio/play"),
}


def dispatch(
    method: str,
    route: str,
    *,
    authorization: Optional[str],
    query: str = "",
    body: bytes = b"",
    content_type: str = "",
    store: Optional[TokenStore] = None,
    upstream_ports: Optional[Mapping[int, int]] = None,
    timeout: float = GATEWAY_TIMEOUT_SEC,
) -> tuple[int, str, bytes]:
    """Authenticate, enforce declared scope, and dispatch to loopback device API."""
    active_store = store or _DEFAULT_STORE
    record = active_store.authenticate(authorization)
    upper = str(method or "GET").upper()
    clean_route = str(route or "").strip("/")

    if upper == "GET" and clean_route == "whoami":
        payload = json.dumps({
            "app_id": record.app_id,
            "generation": record.generation,
            "scopes": sorted(record.scopes),
        }).encode("utf-8")
        return 200, "application/json", payload

    spec = GATEWAY_ROUTES.get((upper, clean_route))
    if spec is None:
        raise DeviceGatewayError(404, "route_not_found", f"unknown device gateway route: {upper} /{clean_route}")
    required_scope, default_port, upstream_path = spec
    if required_scope not in record.scopes:
        raise DeviceGatewayError(
            403,
            "scope_denied",
            f"app {record.app_id!r} lacks required device_api scope {required_scope!r}",
        )
    if len(body) > MAX_GATEWAY_REQUEST_BYTES:
        raise DeviceGatewayError(413, "request_too_large", "gateway request exceeds size limit")

    # For camera/snapshot allow ?stream=main or ?stream=sub safely
    if clean_route == "camera/snapshot" and query == "stream=main":
        upstream_path = "/api/frame.jpeg?src=main"

    port = (upstream_ports or {}).get(default_port, default_port)
    headers: dict[str, str] = {
        "Host": f"127.0.0.1:{port}",
        "X-ReCamera-App-Id": record.app_id,
    }
    if content_type and upper in ("POST", "PUT"):
        headers["Content-Type"] = content_type
    if body:
        headers["Content-Length"] = str(len(body))

    conn = http.client.HTTPConnection("127.0.0.1", port, timeout=timeout)
    try:
        conn.request(upper, upstream_path, body=body if body else None, headers=headers)
        resp = conn.getresponse()
        chunks = []
        total = 0
        while True:
            chunk = resp.read(65536)
            if not chunk:
                break
            total += len(chunk)
            if total > MAX_GATEWAY_RESPONSE_BYTES:
                raise DeviceGatewayError(502, "upstream_response_too_large", "device response too large")
            chunks.append(chunk)
        ctype = resp.getheader("Content-Type") or "application/octet-stream"
        return resp.status, ctype, b"".join(chunks)
    except DeviceGatewayError:
        raise
    except (socket.timeout, TimeoutError) as exc:
        raise DeviceGatewayError(504, "upstream_timeout", "device service timed out") from exc
    except (OSError, http.client.HTTPException) as exc:
        raise DeviceGatewayError(502, "upstream_unavailable", f"device service unreachable: {exc}") from exc
    finally:
        conn.close()
