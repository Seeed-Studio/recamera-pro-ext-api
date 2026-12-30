"""Fixed-origin, bounded cloud downloads for App Center staging.

This module only acquires bytes. The caller reserves upload staging quota and
must run the existing authenticated package preflight before offering install.
In particular, a catalog hash is not a replacement for the device's signature
verification or manifest/permission checks.
"""
from __future__ import annotations

import base64
import binascii
import hashlib
import json
import os
import re
import socket
import ssl
import time
import urllib.error
import urllib.request
from contextlib import contextmanager
from typing import Callable, Optional

from . import capabilities, manifest, paths


CATALOG_URL = "https://sensecraft-statics.seeed.cc/solution-app/recamera_pro/catalog.json"
STORE_ROOT = CATALOG_URL.rsplit("/", 1)[0] + "/"
MAX_CATALOG_BYTES = 2 * 1024 * 1024
MAX_CATALOG_APPS = 500
MAX_APP_RELEASES = 32
MAX_PACKAGE_BYTES = paths.PACKAGE_SIZE_LIMIT_BYTES
MAX_SIGNATURE_BYTES = 16 * 1024
CHUNK_BYTES = 64 * 1024
SOCKET_TIMEOUT_SEC = 10.0
CATALOG_TIMEOUT_SEC = 30.0
DOWNLOAD_TIMEOUT_SEC = 14400.0

_ID = re.compile(r"[a-z0-9][a-z0-9_-]{0,63}\Z")
_VERSION = re.compile(r"[0-9][0-9A-Za-z.+_-]{0,63}\Z")
_ARCH = re.compile(r"[a-z0-9_-]{1,32}\Z")
_HASH = re.compile(r"[0-9a-fA-F]{64}\Z")
_FILE = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,199}\Z")
# Match uploads.PACKAGE_FILENAME_PATTERN: every downloaded file must also pass
# the ordinary local-Web staging and preflight contracts.
_PACKAGE_FILE = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,127}\.tar\.gz\Z")
_IMAGE_FILE = re.compile(r"[a-z0-9][a-z0-9_-]*\.(?:png|jpe?g|webp)\Z", re.I)
_CONTENT_RANGE = re.compile(r"bytes\s+(\d+)-(\d+)/(\d+)\Z")
_RESUMABLE_ERRORS = frozenset(("storePackageFetchFailed", "storeDownloadTimeout"))
Cancelled = Optional[Callable[[], bool]]
# OpenSSL X509_V_ERR_CERT_NOT_YET_VALID and X509_V_ERR_CERT_HAS_EXPIRED.
_CERTIFICATE_TIME_ERRORS = (9, 10)


class _RangeNotSatisfiable(Exception):
    pass


class StoreDownloadError(ValueError):
    def __init__(self, code: str, message: str = "", *, details=None):
        super().__init__(message or code)
        self.code = code
        self.details = details


def _fail(code: str, message: str = ""):
    raise StoreDownloadError(code, message)


def _text(value, limit=4096):
    return value.strip()[:limit] if isinstance(value, str) else ""


def _positive_size(value):
    return isinstance(value, int) and not isinstance(value, bool) and value > 0


def _package_limit(limit=None):
    limits = [MAX_PACKAGE_BYTES, paths.MAX_PKG_BYTES]
    if limit is not None:
        limits.append(limit)
    if not all(_positive_size(value) for value in limits):
        _fail("storePackageInvalid", "invalid package limit")
    return min(limits)


def _check_active(cancelled: Cancelled, deadline=None):
    if cancelled is not None and cancelled():
        _fail("store_cancelled", "store download was cancelled")
    if deadline is not None and time.monotonic() >= deadline:
        _fail("storeDownloadTimeout", "store download timed out")


def _signature(value):
    if not isinstance(value, str) or len(value) > MAX_SIGNATURE_BYTES:
        _fail("storeSignatureInvalid", "a detached package signature is required")
    value = value.strip()
    try:
        der = base64.b64decode(value, validate=True)
    except (ValueError, binascii.Error):
        _fail("storeSignatureInvalid", "invalid signature encoding")
    if (len(der) < 8 or len(der) > 72 or der[0] != 0x30
            or der[1] != len(der) - 2 or der[2] != 0x02):
        _fail("storeSignatureInvalid", "invalid ECDSA signature structure")
    first_length = der[3]
    second_offset = 4 + first_length
    if (first_length < 1 or first_length > 33
            or second_offset + 2 > len(der)
            or der[second_offset] != 0x02):
        _fail("storeSignatureInvalid", "invalid ECDSA signature structure")
    second_length = der[second_offset + 1]
    if (second_length < 1 or second_length > 33
            or second_offset + 2 + second_length != len(der)):
        _fail("storeSignatureInvalid", "invalid ECDSA signature structure")
    return value


def _file(source, prefix):
    if not isinstance(source, dict):
        _fail("storePackageInvalid", "invalid file metadata")
    filename = source.get("filename")
    digest = source.get("sha256")
    size = source.get("size")
    if (not isinstance(filename, str) or not _FILE.fullmatch(filename)
            or ".." in filename
            or source.get("url") != f"{STORE_ROOT}{prefix}/{filename}"
            or not isinstance(digest, str) or not _HASH.fullmatch(digest)
            or not _positive_size(size)):
        _fail("storePackageInvalid", "invalid file URL, filename, size or digest")
    return {"url": source["url"], "filename": filename,
            "sha256": digest.lower(), "size": size}


def _package(source, expected_filename=None):
    result = _file(source, "packages")
    if (not _PACKAGE_FILE.fullmatch(result["filename"])
            or (expected_filename is not None
                and result["filename"] != expected_filename)):
        _fail("storePackageInvalid", "package filename does not match the app")
    if source.get("signature_alg") != "ecdsa-sha256":
        _fail("storeSignatureInvalid", "unsupported signature algorithm")
    result.update(signature=_signature(source.get("signature")),
                  signature_alg="ecdsa-sha256")
    return result


def _image(value, prefix):
    if not isinstance(value, str) or not value.startswith(prefix):
        return ""
    return value if _IMAGE_FILE.fullmatch(value[len(prefix):]) else ""


def _extract_compatibility(source):
    compat = {}
    raw = source.get("compatibility")
    if isinstance(raw, dict):
        for key in ("firmware_version", "kit_api", "sdk_abi", "rknn_runtime", "firmware_api"):
            if key in raw:
                compat[key] = raw[key]
        for key in ("requires_features", "optional_features"):
            if key in raw:
                compat[key] = raw[key]
    if "firmware_version" in source and "firmware_version" not in compat:
        compat["firmware_version"] = source["firmware_version"]
    if "requires_features" in source and "requires_features" not in compat:
        compat["requires_features"] = source["requires_features"]
    return compat


def _normalize_release(app_id, source, caps):
    if not isinstance(source, dict):
        return None
    version = _text(source.get("version"), 64)
    arch = _text(source.get("arch"), 32)
    kit = _text(source.get("kit"), 100)
    models_raw = source.get("models", [])
    compat = _extract_compatibility(source)
    entry = {
        "version": version,
        "arch": arch,
        "kit": kit,
        "package": None,
        "models": [],
        "hasExternalModels": bool(models_raw) if isinstance(models_raw, list) else False,
        "unavailableReason": "",
        "compatibility_details": {},
    }
    if compat:
        entry["compatibility"] = compat
    if "firmware_version" in compat:
        entry["firmware_version"] = compat["firmware_version"]
        entry["device_firmware_version"] = caps.get("firmware_version")
    try:
        if (not _VERSION.fullmatch(version)
                or not _ARCH.fullmatch(arch)
                or not isinstance(models_raw, list)):
            _fail("storePackageInvalid", "invalid app version, architecture or models")
        entry["package"] = _package(
            source.get("package"), f"{app_id}-{version}-{arch}.tar.gz")
        for model in models_raw:
            file = _file(model, f"models/{app_id}")
            if model.get("target_path") != f"/userdata/local/models/{app_id}":
                _fail("storePackageInvalid", "invalid external model target")
            entry["models"].append({**file, "target_path": model["target_path"]})
        if arch != "arm64":
            _fail("storeArchitectureUnsupported", "application architecture is unsupported")
        if entry["hasExternalModels"]:
            _fail("storeExternalModelsUnsupported", "external models cannot be installed by this flow")
        if entry["package"]["size"] > _package_limit():
            _fail("storePackageTooLarge", "package exceeds the device limit")
        if compat:
            if "firmware_version" in compat and not isinstance(compat["firmware_version"], str):
                raise manifest.ManifestValidationError("compatibility.firmware_version must be a string")
            reason, details = capabilities.evaluate_compatibility(compat, caps=caps)
            if reason:
                entry["unavailableReason"] = reason
                entry["compatibility_details"] = details
    except manifest.ManifestValidationError:
        entry["unavailableReason"] = "storePackageInvalid"
    except StoreDownloadError as exc:
        entry["unavailableReason"] = exc.code
    return entry


def _normalize_app(source, current_firmware, *, caps=None):
    if (not isinstance(source, dict) or not isinstance(source.get("id"), str)
            or not _ID.fullmatch(source["id"])):
        return None
    effective_caps = dict(caps) if isinstance(caps, dict) else capabilities.snapshot()
    effective_caps["firmware_version"] = current_firmware
    app_id = source["id"]
    app = {
        "id": app_id,
        "name": _text(source.get("name"), 200) or app_id,
        "name_zh": _text(source.get("name_zh"), 200),
        "description": _text(source.get("description")),
        "description_zh": _text(source.get("description_zh")),
        "scene": _text(source.get("scene"), 100),
        "scene_zh": _text(source.get("scene_zh"), 100),
        "author": _text(source.get("author"), 200),
        "version": _text(source.get("version"), 64),
        "arch": _text(source.get("arch"), 32),
        "kit": _text(source.get("kit"), 100),
        "image": _image(source.get("image"), "/appcenter/apps/"),
        "icon_url": _image(source.get("icon_url"), f"{STORE_ROOT}icons/"),
        "capabilities": [],
        "package": None,
        "models": [],
        "hasExternalModels": bool(source.get("models")),
        "unavailableReason": "",
    }
    if isinstance(source.get("capabilities"), list):
        app["capabilities"] = [value for value in source["capabilities"]
                               if isinstance(value, str)
                               and re.fullmatch(r"[a-z][a-z0-9._-]{0,63}", value)][:32]

    raw_releases = source.get("releases")
    if raw_releases is not None:
        if not isinstance(raw_releases, list) or not raw_releases or len(raw_releases) > MAX_APP_RELEASES:
            app["unavailableReason"] = "storePackageInvalid"
            return app
        evaluated = []
        for raw_rel in raw_releases:
            rel = _normalize_release(app_id, raw_rel, effective_caps)
            if rel is not None:
                evaluated.append(rel)
        if not evaluated:
            app["unavailableReason"] = "storePackageInvalid"
            return app
        compatible = [rel for rel in evaluated if not rel["unavailableReason"]]
        selected = compatible[0] if compatible else evaluated[0]
        newest = evaluated[0]
        app.update({
            "version": selected["version"],
            "arch": selected["arch"],
            "kit": selected["kit"],
            "package": selected["package"],
            "models": selected["models"],
            "hasExternalModels": selected["hasExternalModels"],
            "unavailableReason": selected["unavailableReason"],
        })
        if "firmware_version" in selected:
            app["firmware_version"] = selected["firmware_version"]
            app["device_firmware_version"] = selected["device_firmware_version"]
        if selected.get("compatibility"):
            app["compatibility"] = selected["compatibility"]
        if selected.get("compatibility_details"):
            app["compatibility_details"] = selected["compatibility_details"]
        app["compatible_releases"] = [
            {
                "version": rel["version"],
                "arch": rel["arch"],
                "package": rel["package"],
                "models": rel["models"],
                **({"firmware_version": rel["firmware_version"],
                    "device_firmware_version": rel["device_firmware_version"]}
                   if "firmware_version" in rel else {}),
                **({"compatibility": rel["compatibility"]} if rel.get("compatibility") else {}),
            }
            for rel in compatible
        ]
        if compatible and newest is not selected:
            app["compatible_fallback"] = True
            app["latest_version"] = newest["version"]
            app["latest_unavailable_reason"] = newest["unavailableReason"]
            if newest.get("compatibility_details"):
                app["latest_compatibility_details"] = newest["compatibility_details"]
        return app

    single = _normalize_release(app_id, source, effective_caps)
    app.update({
        "version": single["version"],
        "arch": single["arch"],
        "kit": single["kit"],
        "package": single["package"],
        "models": single["models"],
        "hasExternalModels": single["hasExternalModels"],
        "unavailableReason": single["unavailableReason"],
    })
    if "firmware_version" in single:
        app["firmware_version"] = single["firmware_version"]
        app["device_firmware_version"] = single["device_firmware_version"]
    if single.get("compatibility"):
        app["compatibility"] = single["compatibility"]
    if single.get("compatibility_details"):
        app["compatibility_details"] = single["compatibility_details"]
    return app


def normalize_catalog(source):
    if (not isinstance(source, dict) or type(source.get("schema")) is not int
            or source["schema"] != 1 or not isinstance(source.get("apps"), list)
            or len(source["apps"]) > MAX_CATALOG_APPS):
        _fail("storeCatalogInvalid", "invalid application catalog")
    apps = {}
    caps = capabilities.snapshot()
    current_firmware = caps.get("firmware_version")
    for item in source["apps"]:
        app = _normalize_app(item, current_firmware, caps=caps)
        if app is None:
            continue
        if app["id"] in apps:
            apps[app["id"]]["unavailableReason"] = "storePackageInvalid"
        else:
            apps[app["id"]] = app
    if source["apps"] and not apps:
        _fail("storeCatalogInvalid", "catalog contains no valid application identities")
    runtimes = {}
    if isinstance(source.get("runtimes"), dict):
        for name, package in source["runtimes"].items():
            if not isinstance(name, str) or not _ID.fullmatch(name):
                continue
            try:
                runtimes[name] = _package(package)
            except StoreDownloadError:
                continue
    return {"schema": 1, "generated": _text(source.get("generated"), 64),
            "apps": list(apps.values()), "runtimes": runtimes}


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


def _make_opener():
    # Do not inherit an HTTP proxy, cookies, Basic Auth or device credentials.
    # HTTPS verifies the fixed CDN's certificate and hostname using system CAs.
    return urllib.request.build_opener(
        urllib.request.ProxyHandler({}), _NoRedirect(),
        urllib.request.HTTPSHandler(context=ssl.create_default_context()))


def _network_call(action, *, cancelled, deadline, error_code, allow_416=False):
    try:
        return action()
    except urllib.error.HTTPError as exc:
        code = exc.code
        exc.close()
        _check_active(cancelled, deadline)
        if allow_416 and code == 416:
            raise _RangeNotSatisfiable() from None
        _fail(error_code, f"store returned HTTP {code}")
    except (TimeoutError, socket.timeout) as exc:
        _check_active(cancelled)
        raise StoreDownloadError("storeDownloadTimeout", "store connection timed out") from exc
    except urllib.error.URLError as exc:
        _check_active(cancelled, deadline)
        if isinstance(exc.reason, (TimeoutError, socket.timeout)):
            raise StoreDownloadError("storeDownloadTimeout", "store connection timed out") from exc
        if (isinstance(exc.reason, ssl.SSLCertVerificationError)
                and getattr(exc.reason, "verify_code", None) in _CERTIFICATE_TIME_ERRORS):
            raise StoreDownloadError(
                "storeCertificateTimeInvalid",
                "the store certificate is not valid at the device's current time; "
                "check the device date and time") from exc
        raise StoreDownloadError(error_code, "cannot connect securely to the application store") from exc
    except (OSError, ValueError) as exc:
        _check_active(cancelled, deadline)
        raise StoreDownloadError(error_code, "cannot read the application store response") from exc


@contextmanager
def _open_response(url, *, cancelled, deadline, error_code, range_start=None):
    _check_active(cancelled, deadline)
    headers = {
        "Accept": "application/json" if url == CATALOG_URL else "application/octet-stream",
        "Accept-Encoding": "identity",
        "User-Agent": "reCamera-AppCenter/1",
    }
    if range_start is not None:
        headers["Range"] = f"bytes={range_start}-"
    request = urllib.request.Request(url, headers=headers, method="GET")
    opener = _make_opener()
    _check_active(cancelled, deadline)
    response = _network_call(lambda: opener.open(
        request, timeout=min(SOCKET_TIMEOUT_SEC, deadline - time.monotonic())),
        cancelled=cancelled, deadline=deadline, error_code=error_code,
        allow_416=range_start is not None)
    try:
        _check_active(cancelled, deadline)
        status = response.getcode()
        allowed_statuses = (200, 206) if range_start is not None else (200,)
        if status not in allowed_statuses or response.geturl() != url:
            _fail(error_code, "unexpected store response or redirect")
        if response.headers.get("Content-Encoding", "identity").lower() not in ("", "identity"):
            _fail(error_code, "encoded store responses are unsupported")
        yield response
    finally:
        response.close()


def _response_chunks(response, *, limit, expected=None, cancelled, deadline, error_code,
                     fetch_error):
    declared = response.headers.get("Content-Length")
    if declared is not None:
        try:
            declared = int(declared)
        except (TypeError, ValueError):
            _fail(error_code, "invalid response size")
        if declared < 0 or declared > limit or (expected is not None and declared != expected):
            _fail(error_code, "response size does not match the catalog")
    # HTTPResponse.read1 performs at most one buffered/socket read per call;
    # unlike read(n), a trickle cannot keep it filling n bytes past the deadline.
    read = getattr(response, "read1", None)
    if read is None:
        _fail(error_code, "streaming store responses are required")
    loaded = 0
    while True:
        _check_active(cancelled, deadline)
        chunk = _network_call(lambda: read(min(CHUNK_BYTES, limit - loaded + 1)),
                              cancelled=cancelled, deadline=deadline, error_code=fetch_error)
        _check_active(cancelled, deadline)
        if not chunk:
            break
        loaded += len(chunk)
        if loaded > limit or (expected is not None and loaded > expected):
            _fail(error_code, "response exceeds the declared size")
        yield chunk
    if expected is not None and loaded != expected:
        _fail(error_code, "response was truncated")


def _unique_object(pairs):
    result = {}
    for key, value in pairs:
        if key in result:
            raise ValueError("duplicate catalog field")
        result[key] = value
    return result


def fetch_catalog(*, cancelled: Cancelled = None):
    deadline = time.monotonic() + CATALOG_TIMEOUT_SEC
    with _open_response(CATALOG_URL, cancelled=cancelled, deadline=deadline,
                        error_code="storeCatalogFetchFailed") as response:
        data = bytearray()
        for chunk in _response_chunks(
                response, limit=MAX_CATALOG_BYTES, cancelled=cancelled,
                deadline=deadline, error_code="storeCatalogInvalid",
                fetch_error="storeCatalogFetchFailed"):
            data.extend(chunk)
    try:
        source = json.loads(data.decode("utf-8"), object_pairs_hook=_unique_object)
    except (ValueError, UnicodeError, RecursionError) as exc:
        raise StoreDownloadError("storeCatalogInvalid", "invalid catalog JSON") from exc
    _check_active(cancelled, deadline)
    return normalize_catalog(source)


def _require_available(app):
    reason = app.get("unavailableReason")
    if reason in ("firmwareIncompatible", "firmwareVersionUnknown") and app.get("firmware_version"):
        mismatch = manifest.FirmwareVersionMismatch(
            app["firmware_version"], app.get("device_firmware_version"))
        raise StoreDownloadError(reason, str(mismatch), details=mismatch.details)
    if reason in ("featureIncompatible", "kitIncompatible", "sdkIncompatible",
                  "rknnIncompatible", "firmwareApiIncompatible"):
        details = app.get("compatibility_details") or {}
        raise StoreDownloadError(reason, f"application is incompatible ({reason})",
                                 details=details or None)
    if reason:
        _fail(reason, "application is unavailable in the store")


def resolve_app(app_id, version, *, package_sha256, cancelled: Cancelled = None):
    """Resolve a selection against the device-fetched catalog, including its hash."""
    if (not isinstance(app_id, str) or not _ID.fullmatch(app_id)
            or not isinstance(version, str) or not _VERSION.fullmatch(version)
            or not isinstance(package_sha256, str) or not _HASH.fullmatch(package_sha256)):
        _fail("storePackageInvalid", "invalid application selection")
    wanted_hash = package_sha256.lower()
    catalog = fetch_catalog(cancelled=cancelled)
    for app in catalog["apps"]:
        if app["id"] != app_id:
            continue
        _require_available(app)
        if app["version"] == version and app["package"]["sha256"] == wanted_hash:
            return app
        for rel in app.get("compatible_releases") or ():
            pkg = rel.get("package") or {}
            if rel.get("version") == version and pkg.get("sha256") == wanted_hash:
                merged = dict(app)
                merged.update({
                    "version": rel["version"],
                    "arch": rel["arch"],
                    "package": pkg,
                    "models": rel.get("models") or [],
                    "unavailableReason": "",
                })
                if "firmware_version" in rel:
                    merged["firmware_version"] = rel["firmware_version"]
                    merged["device_firmware_version"] = rel.get("device_firmware_version")
                else:
                    merged.pop("firmware_version", None)
                    merged.pop("device_firmware_version", None)
                if "compatibility" in rel:
                    merged["compatibility"] = rel["compatibility"]
                else:
                    merged.pop("compatibility", None)
                merged.pop("releases", None)
                return merged
        _fail("storeCatalogChanged", "application changed; refresh the store")
    _fail("storeCatalogChanged", "application is no longer in the store")


@contextmanager
def _exclusive_output(path, created):
    descriptor = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL |
                         getattr(os, "O_NOFOLLOW", 0), 0o600)
    created.append(path)
    try:
        output = os.fdopen(descriptor, "wb")
    except BaseException:
        os.close(descriptor)
        raise
    with output:
        yield output
        output.flush()
        os.fsync(output.fileno())


def _unlink_quiet(path):
    try:
        os.unlink(path)
    except FileNotFoundError:
        pass


def _hash_prefix(path, length):
    digest = hashlib.sha256()
    remaining = length
    fd = os.open(path, os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0))
    with os.fdopen(fd, "rb") as stream:
        while remaining > 0:
            chunk = stream.read(min(CHUNK_BYTES, remaining))
            if not chunk:
                _fail("storePackageSizeMismatch", "partial file shorter than expected")
            digest.update(chunk)
            remaining -= len(chunk)
    return digest


def _validate_content_range(response, offset, total_size):
    header = response.headers.get("Content-Range", "")
    match = _CONTENT_RANGE.fullmatch(header.strip()) if isinstance(header, str) else None
    if not match:
        _fail("storePackageSizeMismatch", "missing or invalid Content-Range header")
    start, end, total = (int(match.group(i)) for i in (1, 2, 3))
    if start != offset or end != total_size - 1 or total != total_size:
        _fail("storePackageSizeMismatch", "Content-Range does not match requested slice")


def _move_or_copy(source, destination):
    try:
        os.replace(source, destination)
        try:
            os.chmod(destination, 0o600)
        except OSError:
            pass
        return
    except OSError:
        pass
    flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_NOFOLLOW", 0)
    fd = os.open(destination, flags, 0o600)
    try:
        with os.fdopen(fd, "wb") as out, open(source, "rb") as inp:
            while True:
                chunk = inp.read(CHUNK_BYTES)
                if not chunk:
                    break
                out.write(chunk)
            out.flush()
            os.fsync(out.fileno())
    except BaseException:
        _unlink_quiet(destination)
        raise
    _unlink_quiet(source)


def _download_resumable(package, package_path, resume_path, *, limit, cancelled,
                        deadline, on_progress):
    total_size = package["size"]
    existing = 0
    if os.path.islink(resume_path):
        _unlink_quiet(resume_path)
    elif os.path.isfile(resume_path):
        try:
            size = os.path.getsize(resume_path)
        except OSError:
            size = 0
        if 0 < size < total_size:
            existing = size
        elif size == total_size:
            # Already fully downloaded in partial slot; verify hash before using.
            if _hash_prefix(resume_path, total_size).hexdigest() == package["sha256"]:
                if on_progress is not None:
                    on_progress(total_size, total_size)
                _move_or_copy(resume_path, package_path)
                return
            _unlink_quiet(resume_path)
        else:
            _unlink_quiet(resume_path)

    loaded = existing
    keep_partial = False
    try:
        attempt_range = existing if existing > 0 else None
        for attempt in range(2):
            try:
                with _open_response(package["url"], cancelled=cancelled, deadline=deadline,
                                    error_code="storePackageFetchFailed",
                                    range_start=attempt_range) as response:
                    status = response.getcode()
                    if attempt_range is not None and status == 206:
                        _validate_content_range(response, attempt_range, total_size)
                        digest = _hash_prefix(resume_path, attempt_range)
                        loaded = attempt_range
                        remaining = total_size - attempt_range
                        fd = os.open(resume_path, os.O_RDWR | getattr(os, "O_NOFOLLOW", 0), 0o600)
                        output = os.fdopen(fd, "r+b")
                        output.seek(attempt_range)
                        output.truncate(attempt_range)
                    else:
                        # Server returned 200 (full body) or fresh transfer from byte 0.
                        attempt_range = None
                        digest = hashlib.sha256()
                        loaded = 0
                        remaining = total_size
                        fd = os.open(
                            resume_path,
                            os.O_WRONLY | os.O_CREAT | os.O_TRUNC | getattr(os, "O_NOFOLLOW", 0),
                            0o600,
                        )
                        output = os.fdopen(fd, "wb")
                    with output:
                        if on_progress is not None:
                            on_progress(loaded, total_size)
                        try:
                            for chunk in _response_chunks(
                                    response, limit=limit, expected=remaining,
                                    cancelled=cancelled, deadline=deadline,
                                    error_code="storePackageSizeMismatch",
                                    fetch_error="storePackageFetchFailed"):
                                output.write(chunk)
                                digest.update(chunk)
                                loaded += len(chunk)
                                if on_progress is not None:
                                    on_progress(loaded, total_size)
                        finally:
                            try:
                                output.flush()
                                os.fsync(output.fileno())
                            except OSError:
                                pass
                    if digest.hexdigest() != package["sha256"]:
                        _fail("storePackageHashMismatch", "package digest does not match the catalog")
                    _move_or_copy(resume_path, package_path)
                    return
            except _RangeNotSatisfiable:
                _unlink_quiet(resume_path)
                attempt_range = None
                loaded = 0
                if attempt == 1:
                    _fail("storePackageFetchFailed", "store rejected range request")
    except StoreDownloadError as exc:
        if exc.code in _RESUMABLE_ERRORS and 0 < loaded < total_size:
            keep_partial = True
        raise
    finally:
        if not keep_partial:
            _unlink_quiet(resume_path)


def download_package(app, package_path, signature_path, *,
                     max_package_bytes=None, max_signature_bytes=MAX_SIGNATURE_BYTES,
                     cancelled: Cancelled = None, on_progress=None, resume_path=None):
    """Write verified-size/hash package bytes and its mandatory detached signature.

    The caller owns and reserves the containing private staging directory. Both
    output paths must be absent; no user-supplied destination is accepted by the
    HTTP API. When ``resume_path`` is supplied, transient network/timeout
    failures preserve partial bytes there for HTTP Range resumption on retry;
    cancellations and integrity/size failures remove it immediately.
    """
    _check_active(cancelled)
    validated = _normalize_app(app, manifest.read_firmware_version())
    if validated is None:
        _fail("storePackageInvalid", "invalid application")
    _require_available(app)
    _require_available(validated)
    package = validated["package"]
    limit = _package_limit(max_package_bytes)
    if package["size"] > limit:
        _fail("storePackageTooLarge", "package exceeds the device limit")
    signature = (package["signature"] + "\n").encode("ascii")
    if (not _positive_size(max_signature_bytes)
            or len(signature) > min(max_signature_bytes, MAX_SIGNATURE_BYTES)):
        _fail("storeSignatureInvalid", "signature exceeds the device limit")
    package_path, signature_path = os.fspath(package_path), os.fspath(signature_path)
    deadline = time.monotonic() + DOWNLOAD_TIMEOUT_SEC
    created = []
    try:
        if resume_path is not None:
            if os.path.lexists(package_path):
                raise FileExistsError(package_path)
            _download_resumable(
                package, package_path, os.fspath(resume_path),
                limit=limit, cancelled=cancelled, deadline=deadline,
                on_progress=on_progress,
            )
            created.append(package_path)
        else:
            with _exclusive_output(package_path, created) as output:
                with _open_response(package["url"], cancelled=cancelled, deadline=deadline,
                                    error_code="storePackageFetchFailed") as response:
                    digest = hashlib.sha256()
                    loaded = 0
                    if on_progress is not None:
                        on_progress(0, package["size"])
                    for chunk in _response_chunks(
                            response, limit=limit, expected=package["size"], cancelled=cancelled,
                            deadline=deadline, error_code="storePackageSizeMismatch",
                            fetch_error="storePackageFetchFailed"):
                        output.write(chunk)
                        digest.update(chunk)
                        loaded += len(chunk)
                        if on_progress is not None:
                            on_progress(loaded, package["size"])
                    if digest.hexdigest() != package["sha256"]:
                        _fail("storePackageHashMismatch", "package digest does not match the catalog")
        _check_active(cancelled, deadline)
        with _exclusive_output(signature_path, created) as output:
            output.write(signature)
        _check_active(cancelled, deadline)
        return {"package_path": package_path, "signature_path": signature_path,
                "app_id": validated["id"], "version": validated["version"],
                "filename": package["filename"], "size": package["size"],
                "sha256": package["sha256"]}
    except BaseException as exc:
        for path in reversed(created):
            _unlink_quiet(path)
        if isinstance(exc, OSError):
            raise StoreDownloadError("storePackageWriteFailed", "cannot stage the store package") from exc
        raise
