"""Tests for hosted app reverse proxy (/proxy & /apps/<id>) and manifest actions."""
from __future__ import annotations

import http.client
import http.server
import json
import os
import sys
import threading

import pytest
from jsonschema import Draft202012Validator

ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
sys.path.insert(0, ROOT)

from appmgr import app_proxy, manifest as contract, paths, server  # noqa: E402


def _minimal_v2(**updates):
    value = {
        "manifest_version": 2,
        "id": "proxy-app",
        "name": "Proxy App",
        "version": "1.0.0",
        "type": "self-hosted",
        "entry": "app.py",
        "release": {"sequence": 1, "channel": "stable"},
        "compatibility": {
            "platform_profile": contract.DEFAULT_PLATFORM_PROFILE,
            "arch": "aarch64",
            "python": "==3.11.*",
        },
        "python": {
            "runtime_profile": "system-cp311-rknn232",
            "isolation": "per-release",
            "wheels": [],
            "imports": [],
        },
        "artifacts": [],
        "config_schema": {"revision": 1, "groups": []},
        "resources": {"claims": [], "limits": {"memory_mb": 128}},
        "permissions": {
            "sdk": [],
            "filesystem": {"read": ["app"], "write": ["appdata", "tmp"]},
            "network": {"listen": ["webui"], "outbound": []},
        },
        "health": {
            "protocol": "kit-health-v1",
            "startup_timeout_sec": 30,
            "stabilization_sec": 2,
            "liveness_interval_sec": 10,
            "liveness_failures": 3,
            "restart": {
                "policy": "on-failure",
                "max_attempts": 3,
                "window_sec": 60,
                "backoff_sec": [1, 2, 5],
            },
        },
        "instances": {
            "max": 1,
            "config_scope": "app",
            "data_scope": "app",
            "endpoint_mode": "allocated",
        },
        "capabilities": [],
    }
    value.update(updates)
    return value


@pytest.fixture
def upstream_server():
    captured = []

    class Upstream(http.server.BaseHTTPRequestHandler):
        def log_message(self, *args):
            pass

        def _handle(self):
            length = int(self.headers.get("Content-Length", 0) or 0)
            body = self.rfile.read(length) if length else b""
            captured.append({
                "method": self.command,
                "path": self.path,
                "headers": {k.lower(): v for k, v in self.headers.items()},
                "body": body,
            })
            if self.path == "/redirect":
                self.send_response(302)
                self.send_header("Location", "/dashboard")
                self.send_header("Content-Length", "0")
                self.end_headers()
                return
            payload = json.dumps({
                "ok": True,
                "method": self.command,
                "path": self.path,
                "received_body": body.decode("utf-8", "replace"),
            }).encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(payload)))
            self.end_headers()
            self.wfile.write(payload)

        do_GET = do_POST = do_PUT = do_PATCH = do_DELETE = _handle

    httpd = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Upstream)
    thread = threading.Thread(target=httpd.serve_forever, daemon=True)
    thread.start()
    try:
        yield httpd.server_port, captured
    finally:
        httpd.shutdown()
        httpd.server_close()


def test_manifest_webui_mode_proxy_and_actions_match_json_schema():
    m = _minimal_v2(
        webui={"port": 18080, "scheme": "http", "path": "/", "mode": "both", "proxy": True},
        actions=[
            {
                "id": "enroll_face",
                "title": "Enroll Face",
                "title_zh": "录入人脸",
                "method": "POST",
                "path": "/api/enroll",
                "confirm": True,
                "params": [
                    {"key": "person_name", "type": "string", "title": "Name", "required": True},
                ],
            }
        ],
    )
    assert contract.validate_manifest(m) == 2
    schema_path = os.path.join(
        os.path.dirname(contract.__file__), "schema", "manifest-v2.schema.json"
    )
    with open(schema_path, encoding="utf-8") as source:
        assert list(Draft202012Validator(json.load(source)).iter_errors(m)) == []

    # Actions require webui.port
    no_webui = _minimal_v2(actions=m["actions"])
    with pytest.raises(contract.ManifestValidationError, match="requires a webui.port"):
        contract.validate_manifest(no_webui)


def test_proxy_forwards_loopback_strips_console_credentials_and_rewrites_redirects(upstream_server):
    port, captured = upstream_server
    m = _minimal_v2(
        webui={
            "port": port,
            "scheme": "http",
            "path": "/",
            "mode": "embedded",
            "proxy": True,
            "token": {"file": "tok.txt", "fragment_param": "token"},
        },
    )
    status, headers, body = app_proxy.proxy_http(
        "proxy-app",
        m,
        method="POST",
        subpath="/api/echo",
        query="x=1",
        headers={
            "Cookie": "token=SUPER_SECRET_DEVICE_JWT",
            "Authorization": "Bearer DEVICE_JWT",
            "Content-Type": "application/json",
            "X-Custom": "hello",
        },
        body=b'{"msg":"hi"}',
        prefix="/api/app-center/v1/apps/proxy-app/proxy",
        token_reader=lambda _id, _file: "APP_INTERNAL_TOKEN",
    )
    assert status == 200
    assert json.loads(body)["path"] == "/api/echo?x=1"
    req = captured[-1]
    assert "cookie" not in req["headers"]
    assert "authorization" not in req["headers"]
    assert req["headers"]["x-recamera-app-token"] == "APP_INTERNAL_TOKEN"
    assert req["headers"]["x-forwarded-prefix"] == "/api/app-center/v1/apps/proxy-app/proxy"
    assert req["headers"]["x-custom"] == "hello"

    # Relative Location header gets prefixed cleanly
    r_status, r_headers, _ = app_proxy.proxy_http(
        "proxy-app", m, method="GET", subpath="/redirect", prefix="/apps/proxy-app"
    )
    assert r_status == 302
    assert dict((k.lower(), v) for k, v in r_headers)["location"] == "/apps/proxy-app/dashboard"

    # Path traversal refused
    with pytest.raises(app_proxy.AppProxyError) as bad_path:
        app_proxy.proxy_http("proxy-app", m, method="GET", subpath="/../etc/passwd")
    assert bad_path.value.status == 400

    # Proxy disabled refused
    disabled = _minimal_v2(webui={"port": port, "proxy": False})
    with pytest.raises(app_proxy.AppProxyError) as denied:
        app_proxy.proxy_http("proxy-app", disabled, method="GET", subpath="/")
    assert denied.value.status == 403


def test_http_server_proxy_and_declared_actions_end_to_end(tmp_path, monkeypatch, upstream_server):
    port, captured = upstream_server
    apps = tmp_path / "apps"
    appmgr = tmp_path / "appmgr"
    appdata = tmp_path / "appdata"
    apps.mkdir(); appmgr.mkdir(); appdata.mkdir()
    monkeypatch.setattr(paths, "APPS_DIR", str(apps))
    monkeypatch.setattr(paths, "APPMGR_DIR", str(appmgr))
    monkeypatch.setattr(paths, "APPDATA_DIR", str(appdata))
    monkeypatch.setattr(paths, "STATE_FILE", str(apps / "state.json"))
    monkeypatch.setattr(server.supervisor, "is_running", lambda app_id: 12345 if app_id == "proxy-app" else None)

    app_dir = apps / "proxy-app"
    app_dir.mkdir()
    m = _minimal_v2(
        webui={"port": port, "scheme": "http", "path": "/", "mode": "embedded", "proxy": True},
        actions=[{
            "id": "reset_count",
            "title": "Reset Counter",
            "method": "POST",
            "path": "/api/reset",
        }],
    )
    (app_dir / "manifest.json").write_text(json.dumps(m))

    httpd = server._AppHTTPServer(("127.0.0.1", 0), server._Handler)
    thread = threading.Thread(target=httpd.serve_forever, daemon=True)
    thread.start()
    try:
        conn = http.client.HTTPConnection("127.0.0.1", httpd.server_port, timeout=5)
        try:
            # 1. /apps/<id>/ proxy route works
            conn.request("GET", "/apps/proxy-app/hello?a=2")
            resp = conn.getresponse()
            data = json.loads(resp.read())
            assert resp.status == 200
            assert data["path"] == "/hello?a=2"

            # 2. Declared action invokes upstream /api/reset
            conn.request(
                "POST",
                "/api/app-center/v1/apps/proxy-app/actions/reset_count",
                body=json.dumps({"params": {"scope": "all"}}),
                headers={"Content-Type": "application/json"},
            )
            resp2 = conn.getresponse()
            data2 = json.loads(resp2.read())
            assert resp2.status == 200
            assert data2["ok"] is True
            assert data2["action_id"] == "reset_count"
            assert data2["data"]["path"] == "/api/reset"

            # 3. Undeclared action returns 404
            conn.request(
                "POST",
                "/api/app-center/v1/apps/proxy-app/actions/not_declared",
                body=b"{}",
                headers={"Content-Type": "application/json"},
            )
            resp3 = conn.getresponse()
            resp3.read()
            assert resp3.status == 404
        finally:
            conn.close()
    finally:
        httpd.shutdown()
        httpd.server_close()
