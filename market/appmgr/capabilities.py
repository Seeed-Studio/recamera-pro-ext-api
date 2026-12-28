"""Unified platform capability and runtime version discovery for App Center.

Provides a single authoritative snapshot used by:
  * GET /api/app-center/v1/capabilities (Web UI capability gating)
  * installer preflight (requires_features / optional_features / sdk_abi / rknn_runtime)
  * store catalog normalization (multi-release compatibility resolution)

Deliberately stdlib-only and side-effect-free (no network calls, no socket
connects; only bounded stat/metadata reads).
"""
from __future__ import annotations

import importlib.metadata
import os
import platform
import re
import stat
import sys
from typing import Any, Mapping, Sequence

from . import kitversion, manifest, paths

APPMGR_VERSION = "1.7.0"
CAPABILITIES_API_VERSION = 1

# Authoritative set of App Center platform features supported by this firmware.
PLATFORM_FEATURES: tuple[str, ...] = manifest.SUPPORTED_PLATFORM_FEATURES

_DOTTED_VERSION_RE = re.compile(r"[0-9]+(?:\.[0-9]+){1,3}")
_EXT_SOCKETS: Mapping[str, str] = {
    "frame": "/run/recamera/frame.sock",
    "result": "/run/recamera/result-in.sock",
    "osd": "/run/recamera/osd-in.sock",
    "record": "/run/recamera/record-in.sock",
    "probe": "/run/recamera/probe.sock",
    "inference_control": "/run/recamera/inference-control.sock",
}


def _clean_version(raw: str | None) -> str | None:
    if not isinstance(raw, str):
        return None
    text = raw.strip().lstrip("vV")
    match = _DOTTED_VERSION_RE.match(text)
    return match.group(0) if match else None


def _dist_version(*names: str) -> str | None:
    for name in names:
        try:
            found = _clean_version(importlib.metadata.version(name))
            if found:
                return found
        except importlib.metadata.PackageNotFoundError:
            continue
        except Exception:
            continue
    return None


def detect_sdk_abi() -> str | None:
    """Return the installed recamera-ext / C ABI version if discoverable."""
    env = _clean_version(os.environ.get("APPMGR_SDK_ABI"))
    if env:
        return env
    found = _dist_version("recamera-ext", "recamera_ext")
    if found:
        return found
    # Repository / dev layout fallback: sdk/VERSION next to market/
    repo_version = os.path.normpath(
        os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "..", "sdk", "VERSION")
    )
    try:
        with open(repo_version, "r", encoding="utf-8") as source:
            for line in source.read(1024).splitlines():
                if line.lower().startswith("version:"):
                    parsed = _clean_version(line.split(":", 1)[1].strip().split()[0])
                    if parsed:
                        return parsed
    except OSError:
        pass
    return None


def detect_rknn_runtime() -> str | None:
    """Return the installed RKNN runtime version if discoverable."""
    env = _clean_version(os.environ.get("APPMGR_RKNN_RUNTIME"))
    if env:
        return env
    return _dist_version("rknn-toolkit-lite2", "rknn_toolkit_lite2")


def supported_features() -> tuple[str, ...]:
    """Return the platform feature flags supported by this appmgr instance."""
    override = os.environ.get("APPMGR_PLATFORM_FEATURES")
    if override is not None:
        return tuple(
            token.strip() for token in override.split(",")
            if token.strip()
        )
    return PLATFORM_FEATURES


def detect_ext_endpoints() -> dict[str, bool]:
    """Non-blocking existence check for extension Unix domain sockets."""
    result: dict[str, bool] = {}
    for name, sock_path in _EXT_SOCKETS.items():
        try:
            result[name] = stat.S_ISSOCK(os.stat(sock_path).st_mode)
        except OSError:
            result[name] = False
    return result


def snapshot(*, kit_dir: str | None = None) -> dict[str, Any]:
    """Return a complete, non-secret snapshot of device App Center capabilities."""
    actual_arch = os.environ.get("APPMGR_PLATFORM_ARCH", platform.machine())
    if actual_arch == "arm64":
        actual_arch = "aarch64"
    try:
        kit_api = kitversion.installed_version(kit_dir, api=True)
    except kitversion.KitIncompatible:
        kit_api = None
    try:
        kit_legacy = kitversion.installed_version(kit_dir, api=False)
    except kitversion.KitIncompatible:
        kit_legacy = None
    return {
        "api_version": CAPABILITIES_API_VERSION,
        "firmware_version": manifest.read_firmware_version(),
        "platform_profile": os.environ.get(
            "APPMGR_PLATFORM_PROFILE", manifest.DEFAULT_PLATFORM_PROFILE
        ),
        "arch": actual_arch,
        "python": f"{sys.version_info.major}.{sys.version_info.minor}",
        "versions": {
            "appmgr": APPMGR_VERSION,
            "kit_api": kit_api,
            "kit_legacy": kit_legacy,
            "sdk_abi": detect_sdk_abi(),
            "rknn_runtime": detect_rknn_runtime(),
        },
        "features": list(supported_features()),
        "ext_endpoints": detect_ext_endpoints(),
    }


def evaluate_compatibility(
    compat: Mapping[str, Any] | None,
    *,
    caps: Mapping[str, Any] | None = None,
) -> tuple[str | None, dict[str, Any]]:
    """Evaluate a release compatibility block against device capabilities.

    Returns ``(None, {})`` when compatible, or ``(error_code, details)`` when
    incompatible. Used by store multi-release resolution before downloading.
    """
    if not isinstance(compat, Mapping):
        return None, {}
    device = caps if isinstance(caps, Mapping) else snapshot()
    versions = device.get("versions") if isinstance(device.get("versions"), Mapping) else {}
    device_features = set(device.get("features") or ())

    fw_req = compat.get("firmware_version")
    if isinstance(fw_req, str) and fw_req:
        try:
            manifest.check_firmware_version(fw_req, device.get("firmware_version"))
        except manifest.FirmwareVersionMismatch as exc:
            return exc.code, dict(exc.details)
        except manifest.ManifestValidationError:
            return "storePackageInvalid", {}

    req_features = compat.get("requires_features")
    if isinstance(req_features, Sequence) and not isinstance(req_features, (str, bytes)):
        try:
            manifest.check_required_features(list(req_features), device_features)
        except manifest.FeatureIncompatible as exc:
            return exc.code, dict(exc.details)
        except manifest.ManifestValidationError:
            return "storePackageInvalid", {}

    kit_req = compat.get("kit_api")
    if isinstance(kit_req, str) and kit_req:
        kit_current = versions.get("kit_api")
        if kit_current is not None:
            try:
                manifest.check_runtime_version("kit_api", kit_req, kit_current)
            except manifest.RuntimeVersionMismatch as exc:
                return exc.code, dict(exc.details)
            except manifest.ManifestValidationError:
                return "storePackageInvalid", {}

    for component in ("sdk_abi", "rknn_runtime"):
        req = compat.get(component)
        current = versions.get(component)
        if isinstance(req, str) and req and current is not None:
            try:
                manifest.check_runtime_version(component, req, current)
            except manifest.RuntimeVersionMismatch as exc:
                return exc.code, dict(exc.details)
            except manifest.ManifestValidationError:
                return "storePackageInvalid", {}

    return None, {}
