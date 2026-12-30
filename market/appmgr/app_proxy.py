"""Bounded, loopback-only reverse proxy and declarative actions gateway for apps.

Allows installed, running self-hosted applications with a declared ``webui``
port to be accessed through the main console's HTTPS + JWT edge without
exposing extra host ports or modifying read-only ``/oem`` nginx configs.

Security invariants:
  * Upstream host is hardcoded to ``127.0.0.1`` (zero SSRF surface).
  * Device console ``Cookie`` and ``Authorization`` headers are stripped so
    the device's root JWT is never forwarded to app code.
  * Optional ``webui.token`` is injected as ``X-ReCamera-App-Token``.
  * Both request and response bodies are strictly size- and time-bounded.
  * Declared ``actions[]`` may only invoke manifest-declared paths.
"""
from __future__ import annotations

import http.client
import json
import re
import socket
from typing import Any, Callable, Mapping, Optional

MAX_PROXY_REQUEST_BYTES = 16 * 1024 * 1024
MAX_PROXY_RESPONSE_BYTES = 16 * 1024 * 1024
PROXY_TIMEOUT_SEC = 30.0
ACTION_TIMEOUT_SEC = 15.0
MAX_ACTION_RESPONSE_BYTES = 2 * 1024 * 1024

_HOP_BY_HOP = frozenset((
    "connection",
    "keep-alive",
    "proxy-authenticate",
    "proxy-authorization",
    "te",
    "trailers",
    "transfer-encoding",
    "upgrade",
    "host",
    # Never forward device console session credentials to an app backend.
    "cookie",
    "authorization",
    "x-recamera-app-center-route",
))

_RESPONSE_HOP_BY_HOP = frozenset((
    "connection",
    "keep-alive",
    "proxy-authenticate",
    "proxy-authorization",
    "te",
    "trailers",
    "transfer-encoding",
    "upgrade",
    "content-length",
))

_ALLOWED_PROXY_METHODS = frozenset(("GET", "HEAD", "POST", "PUT", "PATCH", "DELETE", "OPTIONS"))
_ACTION_ID_RE = re.compile(r"[a-z][a-z0-9_-]{0,63}")


class AppProxyError(RuntimeError):
    def __init__(self, status: int, code: str, message: str):
        super().__init__(message)
        self.status = int(status)
        self.code = code


def _resolve_webui_port(app_id: str, manifest: Mapping[str, Any]) -> tuple[int, str, dict]:
    webui = manifest.get("webui") if isinstance(manifest, Mapping) else None
    if not isinstance(webui, Mapping) or not isinstance(webui.get("port"), int):
        raise AppProxyError(404, "webui_not_declared", f"app declares no webui: {app_id}")
    if webui.get("proxy") is False:
        raise AppProxyError(403, "webui_proxy_disabled", f"app webui proxy is disabled: {app_id}")
    scheme = webui.get("scheme") or "http"
    if scheme != "http":
        raise AppProxyError(502, "webui_scheme_unsupported",
                            f"proxied webui only supports local http upstream (got {scheme!r})")
    port = webui["port"]
    if not (1 <= port <= 65535):
        raise AppProxyError(400, "webui_port_invalid", f"invalid webui port: {port}")
    base_path = webui.get("path") or "/"
    return port, base_path, dict(webui)


def _safe_target_path(base_path: str, subpath: str, query: str) -> str:
    raw = subpath if subpath else base_path
    if not raw.startswith("/"):
        raw = "/" + raw
    if any(ord(ch) < 0x20 or ord(ch) == 0x7f for ch in raw):
        raise AppProxyError(400, "invalid_path", "path contains control characters")
    if ".." in raw.split("/"):
        raise AppProxyError(400, "invalid_path", "path must not contain '..' segments")
    if query:
        if any(ord(ch) < 0x20 or ord(ch) == 0x7f for ch in query):
            raise AppProxyError(400, "invalid_query", "query contains control characters")
        return f"{raw}?{query}"
    return raw


def _read_bounded(response: http.client.HTTPResponse, limit: int) -> bytes:
    chunks = []
    total = 0
    while True:
        chunk = response.read(65536)
        if not chunk:
            break
        total += len(chunk)
        if total > limit:
            raise AppProxyError(502, "upstream_response_too_large",
                                f"app response exceeds {limit} bytes")
        chunks.append(chunk)
    return b"".join(chunks)


def proxy_http(
    app_id: str,
    manifest: Mapping[str, Any],
    *,
    method: str,
    subpath: str,
    query: str = "",
    headers: Optional[Mapping[str, str]] = None,
    body: bytes = b"",
    prefix: str = "",
    forwarded_proto: str = "http",
    token_reader: Optional[Callable[[str, str], str]] = None,
    timeout: float = PROXY_TIMEOUT_SEC,
) -> tuple[int, list[tuple[str, str]], bytes]:
    """Forward one HTTP request to ``127.0.0.1:<webui.port>`` safely."""
    upper_method = str(method or "GET").upper()
    if upper_method not in _ALLOWED_PROXY_METHODS:
        raise AppProxyError(405, "method_not_allowed", f"unsupported method: {upper_method}")
    if len(body) > MAX_PROXY_REQUEST_BYTES:
        raise AppProxyError(413, "request_too_large", "request body exceeds proxy limit")

    port, base_path, webui = _resolve_webui_port(app_id, manifest)
    target = _safe_target_path(base_path, subpath, query)

    outbound: dict[str, str] = {}
    for key, value in (headers or {}).items():
        lk = str(key).lower()
        if lk in _HOP_BY_HOP or lk == "content-length":
            continue
        if "\r" in str(value) or "\n" in str(value):
            continue
        outbound[str(key)] = str(value)

    outbound["Host"] = f"127.0.0.1:{port}"
    outbound["X-ReCamera-App-Id"] = app_id
    outbound["X-Forwarded-Proto"] = forwarded_proto or "http"
    if prefix:
        outbound["X-Forwarded-Prefix"] = prefix
    if body:
        outbound["Content-Length"] = str(len(body))

    token_decl = webui.get("token")
    if isinstance(token_decl, Mapping) and token_reader is not None:
        token = token_reader(app_id, token_decl.get("file"))
        if token:
            outbound["X-ReCamera-App-Token"] = token

    conn = http.client.HTTPConnection("127.0.0.1", port, timeout=timeout)
    try:
        conn.request(upper_method, target, body=body if body else None, headers=outbound)
        resp = conn.getresponse()
        payload = b"" if upper_method == "HEAD" else _read_bounded(resp, MAX_PROXY_RESPONSE_BYTES)
        clean_prefix = prefix.rstrip("/")
        resp_headers: list[tuple[str, str]] = []
        for hname, hval in resp.getheaders():
            lh = hname.lower()
            if lh in _RESPONSE_HOP_BY_HOP:
                continue
            if lh == "location" and clean_prefix and hval.startswith("/") and not hval.startswith("//"):
                hval = clean_prefix + hval
            resp_headers.append((hname, hval))
        return resp.status, resp_headers, payload
    except AppProxyError:
        raise
    except (socket.timeout, TimeoutError) as exc:
        raise AppProxyError(504, "upstream_timeout", f"app {app_id} did not respond in time") from exc
    except (OSError, http.client.HTTPException) as exc:
        raise AppProxyError(502, "upstream_unavailable", f"app {app_id} webui is unreachable: {exc}") from exc
    finally:
        conn.close()


def find_declared_action(manifest: Mapping[str, Any], action_id: str) -> Optional[dict]:
    if not isinstance(action_id, str) or not _ACTION_ID_RE.fullmatch(action_id):
        return None
    actions = manifest.get("actions") if isinstance(manifest, Mapping) else None
    if not isinstance(actions, list):
        return None
    for item in actions:
        if isinstance(item, Mapping) and item.get("id") == action_id:
            return dict(item)
    return None


def invoke_declared_action(
    app_id: str,
    manifest: Mapping[str, Any],
    action_id: str,
    params: Optional[Mapping[str, Any]] = None,
    *,
    token_reader: Optional[Callable[[str, str], str]] = None,
    timeout: float = ACTION_TIMEOUT_SEC,
) -> dict[str, Any]:
    """Invoke a manifest-declared action against the running app's loopback API."""
    action = find_declared_action(manifest, action_id)
    if action is None:
        raise AppProxyError(404, "action_not_found", f"unknown action {action_id!r} for app {app_id}")
    if params is not None and not isinstance(params, Mapping):
        raise AppProxyError(400, "invalid_params", "action params must be a JSON object")
    method = str(action.get("method") or "POST").upper()
    path = str(action.get("path") or "/")
    body = b""
    req_headers: dict[str, str] = {"Accept": "application/json"}
    if method != "GET":
        body = json.dumps(dict(params or {}), ensure_ascii=False).encode("utf-8")
        req_headers["Content-Type"] = "application/json"

    status, resp_headers, raw = proxy_http(
        app_id,
        manifest,
        method=method,
        subpath=path,
        headers=req_headers,
        body=body,
        token_reader=token_reader,
        timeout=timeout,
    )
    if len(raw) > MAX_ACTION_RESPONSE_BYTES:
        raise AppProxyError(502, "upstream_response_too_large", "action response is too large")
    content_type = ""
    for k, v in resp_headers:
        if k.lower() == "content-type":
            content_type = v.lower()
            break
    parsed: Any
    if not raw:
        parsed = {}
    elif "json" in content_type:
        try:
            parsed = json.loads(raw.decode("utf-8"))
        except (UnicodeDecodeError, ValueError):
            parsed = {"raw": raw.decode("utf-8", "replace")}
    else:
        try:
            parsed = json.loads(raw.decode("utf-8"))
        except (UnicodeDecodeError, ValueError):
            parsed = {"text": raw.decode("utf-8", "replace")}
    return {
        "app_id": app_id,
        "action_id": action_id,
        "ok": 200 <= status < 300,
        "status": status,
        "data": parsed,
    }
