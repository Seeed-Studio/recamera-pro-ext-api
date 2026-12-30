"""Regression and contract tests for App Center upgrade capabilities:

  * GET /api/app-center/v1/capabilities
  * Manifest v2 compatibility.requires_features / optional_features / visible_when
  * Real sdk_abi & rknn_runtime version enforcement when runtime versions are known
  * Multi-release catalog generation & automatic compatible-release selection
  * One-click rollback (POST /api/app-center/v1/apps/<id>/rollback)
  * Redacted diagnostics snapshot (GET /api/app-center/v1/apps/<id>/diagnostics)
  * Optional purge_data uninstall (DELETE /api/app-center/v1/apps/<id>?purge_data=true)
"""
from __future__ import annotations

import copy
import hashlib
import io
import json
import os
import sys
import tarfile
import time

import pytest
from jsonschema import Draft202012Validator

ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
sys.path.insert(0, ROOT)
sys.path.insert(0, os.path.join(ROOT, "catalog"))

from appmgr import (  # noqa: E402
    capabilities,
    installer,
    manifest as contract,
    operations,
    paths,
    server,
    store_download as store,
)
import gen_catalog  # noqa: E402


SIGNATURE = "MEUCIQCEK1MpkON9KiFlhHwiiZQzA5NMUgA18E4hdZLMsuvwlQIgTd84stOaZHPZ+Kf1pO+Czvcgzs+f85yLu0UGxgpKcH8="


def _minimal_v2(**updates):
    value = {
        "manifest_version": 2,
        "id": "demo-app",
        "name": "Demo App",
        "version": "1.2.3",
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
            "network": {"listen": [], "outbound": []},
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


def _schema_errors(value):
    schema_path = os.path.join(
        os.path.dirname(contract.__file__), "schema", "manifest-v2.schema.json"
    )
    with open(schema_path, encoding="utf-8") as source:
        return list(Draft202012Validator(json.load(source)).iter_errors(value))


def _release_entry(app_id, version, data=b"pkg", **extra):
    filename = f"{app_id}-{version}-arm64.tar.gz"
    return {
        "version": version,
        "arch": "arm64",
        "models": [],
        "package": {
            "url": store.STORE_ROOT + "packages/" + filename,
            "filename": filename,
            "size": len(data),
            "sha256": hashlib.sha256(data).hexdigest(),
            "signature": SIGNATURE,
            "signature_alg": "ecdsa-sha256",
        },
        **extra,
    }


def _make_pkg_tar(path, manifest_dict):
    blob = json.dumps(manifest_dict).encode("utf-8")
    with tarfile.open(path, "w:gz") as tar:
        ti = tarfile.TarInfo("manifest.json")
        ti.size = len(blob)
        tar.addfile(ti, io.BytesIO(blob))
        entry = b"print('ok')\n"
        ei = tarfile.TarInfo("app.py")
        ei.size = len(entry)
        tar.addfile(ei, io.BytesIO(entry))


@pytest.fixture
def layout(tmp_path, monkeypatch):
    apps = tmp_path / "apps"
    appmgr = tmp_path / "appmgr"
    stage = tmp_path / "stage"
    appdata = tmp_path / "appdata"
    venvs = tmp_path / "venvs"
    for d in (apps, appmgr, stage, appdata, venvs):
        d.mkdir()
    monkeypatch.setattr(paths, "APPS_DIR", str(apps))
    monkeypatch.setattr(paths, "APPMGR_DIR", str(appmgr))
    monkeypatch.setattr(paths, "APPSTAGE_DIR", str(stage))
    monkeypatch.setattr(paths, "APPDATA_DIR", str(appdata))
    monkeypatch.setattr(paths, "VENVS_DIR", str(venvs))
    monkeypatch.setattr(paths, "STATE_FILE", str(apps / "state.json"))
    if server._operation_manager_instance is not None:
        server._operation_manager_instance.close()
    monkeypatch.setattr(server, "_operation_manager_instance", None)
    monkeypatch.setattr(server, "_operation_manager_layout", None)
    monkeypatch.setattr(server, "_coordinator_instance", None)
    monkeypatch.setattr(server, "_coordinator_layout", None)
    yield tmp_path
    if server._operation_manager_instance is not None:
        server._operation_manager_instance.close()
        server._operation_manager_instance = None


def _wait_op(op_id: str, timeout: float = 3.0) -> dict:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        op = next(item for item in server._operation_manager().list() if item["id"] == op_id)
        if op["status"] in operations.TERMINAL:
            return op
        time.sleep(0.01)
    pytest.fail(f"operation {op_id} timed out")


def test_manifest_requires_and_optional_features_validate_in_python_and_schema():
    m = _minimal_v2()
    m["compatibility"]["requires_features"] = ["manifest.v2", "app.rollback.v1"]
    m["compatibility"]["optional_features"] = ["future.feature.v9"]
    assert contract.validate_manifest(m) == 2
    assert _schema_errors(m) == []

    # Platform compatibility passes for supported required features and reports unsupported optional ones
    contract.check_platform_compatibility(
        m,
        arch="aarch64",
        python_version=(3, 11),
        available_features=("manifest.v2", "app.rollback.v1"),
    )
    assert contract.unsupported_optional_features(m, ("manifest.v2", "app.rollback.v1")) == [
        "future.feature.v9"
    ]

    # Missing required feature raises structured FeatureIncompatible
    with pytest.raises(contract.FeatureIncompatible) as exc:
        contract.check_platform_compatibility(
            m,
            arch="aarch64",
            python_version=(3, 11),
            available_features=("manifest.v2",),
        )
    assert exc.value.code == "featureIncompatible"
    assert exc.value.details["missing"] == ["app.rollback.v1"]

    # Invalid feature tokens fail both Python and JSON Schema
    bad = copy.deepcopy(m)
    bad["compatibility"]["requires_features"] = ["INVALID FEATURE!"]
    with pytest.raises(contract.ManifestValidationError):
        contract.validate_manifest(bad)
    assert _schema_errors(bad)


def test_runtime_version_checks_enforce_sdk_abi_and_rknn_runtime():
    m = _minimal_v2()
    m["compatibility"]["sdk_abi"] = ">=1.5,<2"
    m["compatibility"]["rknn_runtime"] = "==2.3.2"

    contract.check_platform_compatibility(
        m, arch="aarch64", python_version=(3, 11), sdk_abi="1.5.0", rknn_runtime="2.3.2"
    )

    with pytest.raises(contract.RuntimeVersionMismatch) as sdk_err:
        contract.check_platform_compatibility(
            m, arch="aarch64", python_version=(3, 11), sdk_abi="1.4.0", rknn_runtime="2.3.2"
        )
    assert sdk_err.value.code == "sdkIncompatible"

    with pytest.raises(contract.RuntimeVersionMismatch) as rknn_err:
        contract.check_platform_compatibility(
            m, arch="aarch64", python_version=(3, 11), sdk_abi="1.5.0", rknn_runtime="2.0.0"
        )
    assert rknn_err.value.code == "rknnIncompatible"


def test_visible_when_config_schema_validation_matches_json_schema():
    m = _minimal_v2()
    m["config_schema"]["groups"] = [{
        "key": "general",
        "title": "General",
        "items": [
            {"key": "mode", "type": "enum", "apply": "live", "options": ["simple", "advanced"], "default": "simple"},
            {
                "key": "threshold",
                "type": "number",
                "apply": "live",
                "default": 0.5,
                "visible_when": {"key": "mode", "equals": "advanced"},
            },
        ],
    }]
    assert contract.validate_manifest(m) == 2
    assert _schema_errors(m) == []

    # Self-reference rejected
    bad_self = copy.deepcopy(m)
    bad_self["config_schema"]["groups"][0]["items"][1]["visible_when"] = {
        "key": "threshold", "equals": 0.5
    }
    with pytest.raises(contract.ManifestValidationError, match="cannot reference itself"):
        contract.validate_manifest(bad_self)

    # Unknown reference rejected
    bad_ref = copy.deepcopy(m)
    bad_ref["config_schema"]["groups"][0]["items"][1]["visible_when"] = {
        "key": "nonexistent", "truthy": True
    }
    with pytest.raises(contract.ManifestValidationError, match="unknown config key"):
        contract.validate_manifest(bad_ref)


def test_v1_capabilities_snapshot_reports_versions_and_features(tmp_path, monkeypatch):
    ota = tmp_path / "ota_version"
    ota.write_text("V1.3.3\n")
    monkeypatch.setattr(contract, "OTA_VERSION_FILE", str(ota))
    monkeypatch.setenv("APPMGR_SDK_ABI", "1.5.0")
    monkeypatch.setenv("APPMGR_RKNN_RUNTIME", "2.3.2")

    snap = server.do_v1_capabilities()
    assert snap["api_version"] == 1
    assert snap["firmware_version"] == "V1.3.3"
    assert snap["versions"]["sdk_abi"] == "1.5.0"
    assert snap["versions"]["rknn_runtime"] == "2.3.2"
    assert "app.rollback.v1" in snap["features"]
    assert "store.multi_release.v1" in snap["features"]
    assert "schema.visible_when.v1" in snap["features"]


def test_multi_release_store_selects_highest_compatible_version_for_old_firmware(tmp_path, monkeypatch):
    ota = tmp_path / "ota_version"
    ota.write_text("V1.3.2\n")
    monkeypatch.setattr(contract, "OTA_VERSION_FILE", str(ota))

    rel_new = _release_entry(
        "demo", "2.0.0", b"new-bytes",
        firmware_version=">=1.3.3",
        compatibility={"firmware_version": ">=1.3.3", "requires_features": ["future.feature.v9"]},
    )
    rel_old = _release_entry(
        "demo", "1.5.0", b"old-bytes",
        firmware_version=">=1.2.0",
        compatibility={"firmware_version": ">=1.2.0"},
    )
    app_raw = {
        "id": "demo",
        "name": "Demo",
        "version": "2.0.0",
        "arch": "arm64",
        "models": [],
        "package": rel_new["package"],
        "firmware_version": ">=1.3.3",
        "releases": [rel_new, rel_old],
    }

    catalog = store.normalize_catalog({"schema": 1, "apps": [app_raw]})
    selected = catalog["apps"][0]
    assert selected["unavailableReason"] == ""
    assert selected["version"] == "1.5.0"
    assert selected["package"]["sha256"] == rel_old["package"]["sha256"]
    assert selected["compatible_fallback"] is True
    assert selected["latest_version"] == "2.0.0"
    assert selected["latest_unavailable_reason"] == "firmwareIncompatible"
    assert len(selected["compatible_releases"]) == 1

    # On newer firmware without the required feature, it still falls back cleanly
    ota.write_text("V1.4.0\n")
    catalog_new_fw = store.normalize_catalog({"schema": 1, "apps": [app_raw]})
    selected2 = catalog_new_fw["apps"][0]
    assert selected2["version"] == "1.5.0"
    assert selected2["latest_unavailable_reason"] == "featureIncompatible"
    assert selected2["latest_compatibility_details"]["missing"] == ["future.feature.v9"]


def test_gen_catalog_multi_version_groups_same_app_id(tmp_path):
    dist = tmp_path / "dist"
    dist.mkdir()
    m1 = _minimal_v2(version="1.0.0", release={"sequence": 1, "channel": "stable"})
    m1["compatibility"]["firmware_version"] = ">=1.2.0"
    m2 = _minimal_v2(version="2.0.0", release={"sequence": 2, "channel": "stable"})
    m2["compatibility"]["firmware_version"] = ">=1.3.3"
    m2["compatibility"]["requires_features"] = ["app.rollback.v1"]

    _make_pkg_tar(dist / "demo-app-1.0.0-arm64.tar.gz", m1)
    _make_pkg_tar(dist / "demo-app-2.0.0-arm64.tar.gz", m2)

    cat = gen_catalog.build_catalog(
        str(dist), "https://cdn.example/packages/",
        models_dir=str(tmp_path / "models"),
        models_spec_path=str(tmp_path / "missing.json"),
        runtimes_dir=str(tmp_path / "rt"),
        icons_dir=str(tmp_path / "icons"),
        multi_version=True,
    )
    assert len(cat["apps"]) == 1
    app = cat["apps"][0]
    assert app["version"] == "2.0.0"
    assert [r["version"] for r in app["releases"]] == ["2.0.0", "1.0.0"]
    assert app["releases"][0]["compatibility"]["requires_features"] == ["app.rollback.v1"]
    assert app["releases"][1]["firmware_version"] == ">=1.2.0"


def _make_v2_pkg_tar(path, manifest_dict, entry_source=b"print('ok')\n"):
    manifest_bytes = contract.canonical_json(manifest_dict)
    files = {
        "manifest.json": {
            "sha256": hashlib.sha256(manifest_bytes).hexdigest(),
            "size": len(manifest_bytes),
        },
        "app.py": {
            "sha256": hashlib.sha256(entry_source).hexdigest(),
            "size": len(entry_source),
        },
    }
    lock, bom = contract.make_release_metadata(manifest_dict, files)
    lock_bytes = contract.canonical_json(lock)
    members = [
        ("manifest.json", manifest_bytes),
        ("app.py", entry_source),
        (contract.RELEASE_LOCK_PATH, lock_bytes),
        (contract.BOM_PATH, bom),
    ]
    with tarfile.open(path, "w:gz") as tar:
        for name, data in members:
            ti = tarfile.TarInfo(name)
            ti.size = len(data)
            tar.addfile(ti, io.BytesIO(data))
    return lock["release_id"]


def test_rollback_diagnostics_redaction_and_purge_data_uninstall(layout, monkeypatch):
    monkeypatch.setattr(paths, "ALLOWED_PKG_ROOTS", (str(layout),))
    monkeypatch.setattr(paths, "MIN_UPLOAD_FREE_BYTES", 0)
    monkeypatch.setenv("APPMGR_PLATFORM_ARCH", "aarch64")

    app_id = "demo-app"
    m_old = _minimal_v2(version="1.0.0", release={"sequence": 1, "channel": "stable"})
    m_new = _minimal_v2(version="2.0.0", release={"sequence": 2, "channel": "stable"})
    m_new["config_schema"]["groups"] = [{
        "key": "auth",
        "title": "Auth",
        "items": [
            {"key": "api_token", "type": "password", "apply": "restart", "default": ""},
            {"key": "host", "type": "string", "apply": "live", "default": "example.local"},
        ],
    }]

    pkg_v1 = layout / "demo-app-1.0.0-arm64.tar.gz"
    pkg_v2 = layout / "demo-app-2.0.0-arm64.tar.gz"
    rel_v1 = _make_v2_pkg_tar(pkg_v1, m_old, b"print('v1')\n")
    _make_v2_pkg_tar(pkg_v2, m_new, b"print('v2')\n")

    # Install v1 then upgrade to v2 using real installer transactions
    installer.install(str(pkg_v1), allow_unsigned=True)
    installer.install(str(pkg_v2), allow_unsigned=True)

    live_dir = layout / "apps" / app_id
    prev_dir = layout / "apps" / f"{app_id}.prev"
    data_dir = layout / "appdata" / app_id
    data_dir.mkdir(exist_ok=True)
    (data_dir / "config.json").write_text(json.dumps({
        "api_token": "super-secret-value",
        "host": "camera.local",
    }))

    # 1. Diagnostics redacts password/token fields while keeping safe config
    diag = server.do_v1_diagnostics(app_id)
    assert diag["app"]["version"] == "2.0.0"
    assert diag["app"]["rollback"] == {
        "available": True,
        "previous_version": "1.0.0",
        "previous_release_id": rel_v1,
    }
    assert diag["config"]["api_token"] == "***REDACTED***"
    assert diag["config"]["host"] == "camera.local"
    assert "features" in diag["capabilities"]

    # 2. Rollback restores v1.0.0 cleanly (code + per-release python venv)
    submitted = server.do_v1_rollback(app_id)
    op = _wait_op(submitted["operation"]["id"])
    assert op["status"] == "succeeded", op
    assert json.loads((live_dir / "manifest.json").read_text())["version"] == "1.0.0"
    assert not prev_dir.exists()
    assert installer.previous_release_info(app_id) == {"available": False}
    with pytest.raises(FileNotFoundError):
        server.do_v1_rollback(app_id)

    # 3. Uninstall with purge_data=True deletes appdata directory
    del_sub = server.do_v1_delete(app_id, purge_data=True)
    del_op = _wait_op(del_sub["operation"]["id"])
    assert del_op["status"] == "succeeded", del_op
    assert not live_dir.exists()
    assert not data_dir.exists()
