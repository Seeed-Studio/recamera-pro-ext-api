"""Phase 4 tests: scoped Device API Gateway, SDK client, and content-addressed pool deduplication."""
from __future__ import annotations

import errno
import hashlib
import io
import json
import os
import stat
import sys
import tarfile
import threading
import urllib.error
import urllib.request
from http.server import BaseHTTPRequestHandler, HTTPServer

import pytest

_MARKET_DIR = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
_REPO_ROOT = os.path.dirname(_MARKET_DIR)
for _p in (_MARKET_DIR, _REPO_ROOT):
    if _p not in sys.path:
        sys.path.insert(0, _p)

from appmgr import (  # noqa: E402
    capabilities,
    device_gateway,
    durability,
    installer,
    manifest as contract,
    paths,
    server,
    shared_pool,
    supervisor,
)
from kit.device_gateway import DeviceGatewayClient, DeviceGatewayClientError  # noqa: E402


def _manifest_v2(
    app_id: str,
    *,
    device_api=None,
    artifacts=None,
    sequence: int = 1,
):
    permissions = {
        "sdk": ["frame.read", "npu.infer"],
        "filesystem": {"read": ["app"], "write": ["appdata", "tmp"]},
        "network": {"listen": [], "outbound": []},
    }
    if device_api is not None:
        permissions["device_api"] = list(device_api)
    return {
        "manifest_version": 2,
        "id": app_id,
        "name": f"App {app_id}",
        "version": f"1.0.{sequence}",
        "type": "self-hosted",
        "entry": "src/main.py",
        "release": {"sequence": sequence, "channel": "stable"},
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
        "artifacts": list(artifacts or []),
        "config_schema": {"revision": 1, "groups": []},
        "resources": {
            "claims": [
                {"name": "camera.frames", "mode": "shared", "required": True},
            ],
        },
        "permissions": permissions,
        "health": {
            "protocol": "kit-health-v1",
            "startup_timeout_sec": 30,
            "stabilization_sec": 1,
            "liveness_interval_sec": 10,
            "liveness_failures": 3,
            "restart": {
                "policy": "on-failure",
                "max_attempts": 3,
                "window_sec": 60,
                "backoff_sec": [1, 2],
            },
        },
        "instances": {
            "max": 1,
            "config_scope": "app",
            "data_scope": "app",
            "endpoint_mode": "allocated",
        },
        "capabilities": ["video"],
    }


def _build_v2_package(path: str, app_id: str, *, extra_files: dict[str, bytes], artifacts: list[dict]):
    manifest = _manifest_v2(app_id, artifacts=artifacts)
    files = {
        "manifest.json": contract.canonical_json(manifest),
        "src/main.py": b"# entry\n",
        **extra_files,
    }
    records = {
        name: {"sha256": hashlib.sha256(data).hexdigest(), "size": len(data)}
        for name, data in files.items()
    }
    lock, bom = contract.make_release_metadata(manifest, records)
    files[contract.BOM_PATH] = bom
    files[contract.RELEASE_LOCK_PATH] = contract.canonical_json(lock)
    with tarfile.open(path, "w:gz") as archive:
        for name, data in sorted(files.items()):
            info = tarfile.TarInfo(name)
            info.size = len(data)
            info.mode = 0o644
            archive.addfile(info, io.BytesIO(data))
    return path, manifest, lock


@pytest.fixture
def layout(tmp_path, monkeypatch):
    apps = tmp_path / "apps"
    appmgr_dir = tmp_path / "appmgr"
    appdata = tmp_path / "appdata"
    venvs = tmp_path / "venvs"
    pool = tmp_path / "pool"
    for d in (apps, appmgr_dir, appdata, venvs, pool):
        d.mkdir()
    monkeypatch.setattr(paths, "APPS_DIR", str(apps))
    monkeypatch.setattr(paths, "APPMGR_DIR", str(appmgr_dir))
    monkeypatch.setattr(paths, "APPDATA_DIR", str(appdata))
    monkeypatch.setattr(paths, "VENVS_DIR", str(venvs))
    monkeypatch.setattr(paths, "STATE_FILE", str(apps / "state.json"))
    monkeypatch.setattr(paths, "ALLOWED_PKG_ROOTS", (str(tmp_path),))
    monkeypatch.setattr(paths, "REQUIRE_SIGNATURE", False)
    monkeypatch.setenv("APPMGR_POOL_DIR", str(pool))
    monkeypatch.setenv("APPMGR_PLATFORM_ARCH", "aarch64")
    monkeypatch.setenv("APPMGR_PLATFORM_PYTHON", sys.executable)
    monkeypatch.setenv("APPMGR_WHEELHOUSE_DIR", str(tmp_path / "wheelhouse"))
    server.cache_clear()
    return tmp_path


@pytest.fixture
def fresh_token_store(monkeypatch):
    store = device_gateway.TokenStore()
    monkeypatch.setattr(device_gateway, "_DEFAULT_STORE", store)
    return store


def test_phase4_capabilities_and_manifest_device_api_validation():
    features = set(capabilities.supported_features())
    assert "permissions.device_api.v1" in features
    assert "pool.content_dedup.v1" in features

    valid = _manifest_v2("gw-ok", device_api=["device.info.read", "camera.snapshot.read", "gpio.write"])
    assert contract.validate_manifest(valid) == 2

    bad_scope = _manifest_v2("gw-bad", device_api=["system.root.exec"])
    with pytest.raises(contract.ManifestValidationError, match="device_api"):
        contract.validate_manifest(bad_scope)

    bad_type = _manifest_v2("gw-bad2", device_api=[])
    bad_type["permissions"]["device_api"] = "device.info.read"
    with pytest.raises(contract.ManifestValidationError, match="device_api"):
        contract.validate_manifest(bad_type)

    schema_path = os.path.join(_MARKET_DIR, "appmgr", "schema", "manifest-v2.schema.json")
    with open(schema_path, "r", encoding="utf-8") as src:
        schema = json.load(src)
    perm_props = schema["properties"]["permissions"]["properties"]
    assert "device_api" in perm_props
    assert "device.info.read" in perm_props["device_api"]["items"]["enum"]


def test_supervisor_build_env_mints_and_scrubs_device_gateway_token(monkeypatch, fresh_token_store):
    monkeypatch.setenv("RECAMERA_APP_TOKEN", "leaked-parent-token")
    monkeypatch.setenv("RECAMERA_DEVICE_GATEWAY_URL", "http://evil.invalid")

    no_perm_manifest = _manifest_v2("plain-app")
    env_plain = supervisor._build_env("plain-app", no_perm_manifest, instance_generation=3)
    assert "RECAMERA_APP_TOKEN" not in env_plain
    assert "RECAMERA_DEVICE_GATEWAY_URL" not in env_plain

    gw_manifest = _manifest_v2("gw-app", device_api=["device.info.read", "gpio.read"])
    env_gw = supervisor._build_env("gw-app", gw_manifest, instance_generation=7)
    assert env_gw["RECAMERA_APP_TOKEN"]
    assert env_gw["RECAMERA_DEVICE_GATEWAY_URL"].endswith("/api/app-center/v1/device-gateway")

    rec = fresh_token_store.authenticate("Bearer " + env_gw["RECAMERA_APP_TOKEN"])
    assert rec.app_id == "gw-app"
    assert rec.generation == 7
    assert rec.scopes == frozenset({"device.info.read", "gpio.read"})


def test_device_gateway_http_end_to_end_with_sdk_client(monkeypatch, fresh_token_store):
    received_upstream = []

    class _MockUpstream(BaseHTTPRequestHandler):
        def log_message(self, *args):
            pass

        def do_GET(self):
            received_upstream.append(("GET", self.path, self.headers.get("X-ReCamera-App-Id")))
            if self.path == "/cgi-bin/entry.cgi/system/device-info":
                body = json.dumps({"model": "reCamera-Pro", "fw": "2.4.0"}).encode("utf-8")
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)
                return
            if self.path == "/api/frame.jpeg?src=main":
                body = b"\xff\xd8\xffMAIN_JPEG"
                self.send_response(200)
                self.send_header("Content-Type", "image/jpeg")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)
                return
            self.send_response(404)
            self.end_headers()

        def do_PUT(self):
            length = int(self.headers.get("Content-Length", 0) or 0)
            raw = self.rfile.read(length) if length else b""
            received_upstream.append(("PUT", self.path, self.headers.get("X-ReCamera-App-Id"), raw))
            body = json.dumps({"ok": True, "echo": json.loads(raw.decode("utf-8"))}).encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

    upstream = HTTPServer(("127.0.0.1", 0), _MockUpstream)
    up_port = upstream.server_address[1]
    up_thread = threading.Thread(target=upstream.serve_forever, daemon=True)
    up_thread.start()

    monkeypatch.setitem(
        device_gateway.GATEWAY_ROUTES,
        ("GET", "device/info"),
        ("device.info.read", up_port, "/cgi-bin/entry.cgi/system/device-info"),
    )
    monkeypatch.setitem(
        device_gateway.GATEWAY_ROUTES,
        ("GET", "camera/snapshot"),
        ("camera.snapshot.read", up_port, "/api/frame.jpeg?src=sub"),
    )
    monkeypatch.setitem(
        device_gateway.GATEWAY_ROUTES,
        ("PUT", "gpio"),
        ("gpio.write", up_port, "/cgi-bin/entry.cgi/peripherals/gpio"),
    )

    httpd = server._AppHTTPServer(("127.0.0.1", 0), server._Handler)
    port = httpd.server_address[1]
    http_thread = threading.Thread(target=httpd.serve_forever, daemon=True)
    http_thread.start()

    try:
        base_url = f"http://127.0.0.1:{port}/api/app-center/v1/device-gateway"

        # 1. Missing token -> 401
        opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
        with pytest.raises(urllib.error.HTTPError) as exc_unauth:
            opener.open(f"{base_url}/whoami")
        assert exc_unauth.value.code == 401

        # 2. Issue scoped token and test via SDK DeviceGatewayClient.from_env()
        token = fresh_token_store.issue(
            "demo-gw",
            ["device.info.read", "camera.snapshot.read", "gpio.write"],
            generation=4,
        )
        monkeypatch.setenv("RECAMERA_DEVICE_GATEWAY_URL", base_url)
        monkeypatch.setenv("RECAMERA_APP_TOKEN", token)
        client = DeviceGatewayClient.from_env()

        me = client.whoami()
        assert me == {
            "app_id": "demo-gw",
            "generation": 4,
            "scopes": ["camera.snapshot.read", "device.info.read", "gpio.write"],
        }

        info = client.get_device_info()
        assert info == {"model": "reCamera-Pro", "fw": "2.4.0"}

        snap = client.capture_snapshot(stream="main")
        assert snap == b"\xff\xd8\xffMAIN_JPEG"

        gpio_resp = client.set_gpio({"pin": 12, "value": 1})
        assert gpio_resp == {"ok": True, "echo": {"pin": 12, "value": 1}}

        # 3. Undeclared scope -> 403 scope_denied
        with pytest.raises(DeviceGatewayClientError) as exc_denied:
            client.play_audio({"clip": "beep.wav"})
        assert exc_denied.value.status == 403
        assert exc_denied.value.code == "scope_denied"

        # 4. Revoke token -> subsequent call returns 401
        fresh_token_store.revoke("demo-gw")
        with pytest.raises(DeviceGatewayClientError) as exc_revoked:
            client.whoami()
        assert exc_revoked.value.status == 401

        assert ("GET", "/cgi-bin/entry.cgi/system/device-info", "demo-gw") in received_upstream
        assert ("GET", "/api/frame.jpeg?src=main", "demo-gw") in received_upstream
    finally:
        httpd.shutdown()
        httpd.server_close()
        upstream.shutdown()
        upstream.server_close()


def test_installer_deduplicates_content_artifacts_and_preserves_durability(layout):
    shared_bytes = b"RKNN_SHARED_MODEL_PAYLOAD_" * 256
    shared_sha = hashlib.sha256(shared_bytes).hexdigest()
    private_bytes = b"PRIVATE_APP_WEIGHTS"
    private_sha = hashlib.sha256(private_bytes).hexdigest()

    artifacts = [
        {
            "id": "shared-detector",
            "kind": "rknn",
            "source": "bundled",
            "file": "models/shared.rknn",
            "mount": "models/shared.rknn",
            "sha256": shared_sha,
            "size": len(shared_bytes),
            "required": True,
            "share_scope": "content",
        },
        {
            "id": "private-config",
            "kind": "data",
            "source": "bundled",
            "file": "models/private.dat",
            "mount": "models/private.dat",
            "sha256": private_sha,
            "size": len(private_bytes),
            "required": True,
            "share_scope": "private",
        },
    ]

    pkg1, _, _ = _build_v2_package(
        str(layout / "app-one.tar.gz"),
        "app-one",
        extra_files={"models/shared.rknn": shared_bytes, "models/private.dat": private_bytes},
        artifacts=artifacts,
    )
    pkg2, _, _ = _build_v2_package(
        str(layout / "app-two.tar.gz"),
        "app-two",
        extra_files={"models/shared.rknn": shared_bytes, "models/private.dat": private_bytes},
        artifacts=artifacts,
    )

    cand1 = installer.prepare(pkg1, allow_unsigned=True)
    installer.commit_prepared(cand1)
    durability.verify_tree(paths.app_dir("app-one"), cand1.integrity)

    cand2 = installer.prepare(pkg2, allow_unsigned=True)
    installer.commit_prepared(cand2)
    durability.verify_tree(paths.app_dir("app-two"), cand2.integrity)

    blob_path = shared_pool.resolve(shared_sha)
    assert blob_path is not None
    st_blob = os.lstat(blob_path)
    st_one = os.lstat(os.path.join(paths.app_dir("app-one"), "models/shared.rknn"))
    st_two = os.lstat(os.path.join(paths.app_dir("app-two"), "models/shared.rknn"))
    assert (st_one.st_dev, st_one.st_ino) == (st_blob.st_dev, st_blob.st_ino)
    assert (st_two.st_dev, st_two.st_ino) == (st_blob.st_dev, st_blob.st_ino)
    assert stat.S_IMODE(st_one.st_mode) == 0o444

    # Private artifact must NOT be pooled or hardlinked across apps
    assert shared_pool.resolve(private_sha) is None
    st_priv1 = os.lstat(os.path.join(paths.app_dir("app-one"), "models/private.dat"))
    st_priv2 = os.lstat(os.path.join(paths.app_dir("app-two"), "models/private.dat"))
    assert st_priv1.st_ino != st_priv2.st_ino

    st_before = shared_pool.stats()
    assert st_before["blob_count"] == 1
    assert st_before["referenced_blobs"] == 1
    assert st_before["unreferenced_blobs"] == 0

    # Uninstall app-one -> blob still referenced by app-two
    server.do_uninstall("app-one")
    gc_mid = shared_pool.gc()
    assert gc_mid["removed_blobs"] == 0
    assert shared_pool.resolve(shared_sha) is not None

    # Uninstall app-two -> blob becomes unreferenced and GC reclaims it
    server.do_uninstall("app-two")
    st_after = shared_pool.stats()
    assert st_after["unreferenced_blobs"] == 1
    assert st_after["reclaimable_bytes"] == len(shared_bytes)

    gc_final = shared_pool.gc()
    assert gc_final["removed_blobs"] == 1
    assert gc_final["reclaimed_bytes"] == len(shared_bytes)
    assert shared_pool.resolve(shared_sha) is None


def test_installer_pool_dedup_survives_exdev_cross_device_link(layout, monkeypatch):
    shared_bytes = b"CROSS_DEVICE_FALLBACK"
    shared_sha = hashlib.sha256(shared_bytes).hexdigest()
    artifacts = [
        {
            "id": "shared-data",
            "kind": "data",
            "source": "bundled",
            "file": "models/shared.dat",
            "mount": "models/shared.dat",
            "sha256": shared_sha,
            "size": len(shared_bytes),
            "required": True,
            "share_scope": "content",
        },
    ]
    pkg, _, _ = _build_v2_package(
        str(layout / "exdev-app.tar.gz"),
        "exdev-app",
        extra_files={"models/shared.dat": shared_bytes},
        artifacts=artifacts,
    )

    def _raise_exdev(src, dst):
        raise OSError(errno.EXDEV, "Invalid cross-device link")

    monkeypatch.setattr(os, "link", _raise_exdev)
    cand = installer.prepare(pkg, allow_unsigned=True)
    installer.commit_prepared(cand)
    durability.verify_tree(paths.app_dir("exdev-app"), cand.integrity)

    installed_file = os.path.join(paths.app_dir("exdev-app"), "models/shared.dat")
    assert open(installed_file, "rb").read() == shared_bytes
