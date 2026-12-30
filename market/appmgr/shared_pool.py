"""Content-addressed shared asset pool (wheels & models) with ref-counted GC.

Deduplicates large wheels and shared model artifacts across applications under
``<POOL_DIR>/sha256/<prefix>/<digest>`` as immutable read-only blobs. Reference
ownership is persisted atomically in ``<POOL_DIR>/refs.json`` so uninstalling
an application releases its references and GC reclaims only blobs with zero
owners.
"""
from __future__ import annotations

import hashlib
import json
import os
import re
import shutil
import stat
import tempfile
import threading
from typing import Any

from . import durability, paths

_SHA256_RE = re.compile(r"[0-9a-f]{64}")
_LOCK = threading.RLock()
MAX_REFS_BYTES = 4 * 1024 * 1024


class SharedPoolError(RuntimeError):
    pass


def _pool_root() -> str:
    return paths.shared_pool_dir()


def _refs_path() -> str:
    return os.path.join(_pool_root(), "refs.json")


def _blob_path(digest: str) -> str:
    if not isinstance(digest, str) or not _SHA256_RE.fullmatch(digest):
        raise SharedPoolError(f"invalid sha256 digest: {digest!r}")
    return os.path.join(_pool_root(), "sha256", digest[:2], digest)


def _load_refs() -> dict[str, dict[str, Any]]:
    try:
        with open(_refs_path(), "rb") as src:
            raw = src.read(MAX_REFS_BYTES + 1)
        if len(raw) > MAX_REFS_BYTES:
            raise SharedPoolError("shared pool refs.json exceeds size limit")
        doc = json.loads(raw.decode("utf-8"))
        entries = doc.get("blobs") if isinstance(doc, dict) else None
        return entries if isinstance(entries, dict) else {}
    except FileNotFoundError:
        return {}
    except (OSError, ValueError) as exc:
        raise SharedPoolError(f"cannot read shared pool refs: {exc}") from exc


def _save_refs(blobs: dict[str, dict[str, Any]]) -> None:
    root = _pool_root()
    os.makedirs(root, exist_ok=True)
    payload = (json.dumps({"schema_version": 1, "blobs": blobs},
                          sort_keys=True, separators=(",", ":")) + "\n").encode("utf-8")
    fd, tmp = tempfile.mkstemp(prefix=".refs.", dir=root)
    try:
        os.fchmod(fd, 0o600)
        with os.fdopen(fd, "wb") as out:
            out.write(payload)
            out.flush()
            os.fsync(out.fileno())
        os.replace(tmp, _refs_path())
        tmp = None
        durability.fsync_dir(root)
    finally:
        if tmp and os.path.exists(tmp):
            os.unlink(tmp)


def _sha256_file(path: str) -> tuple[str, int]:
    h = hashlib.sha256()
    size = 0
    with open(path, "rb") as src:
        for chunk in iter(lambda: src.read(1 << 20), b""):
            h.update(chunk)
            size += len(chunk)
    return h.hexdigest(), size


def ingest(source_path: str, expected_sha256: str, *,
           owner_app_id: str, kind: str = "artifact",
           filename: str = "") -> dict[str, Any]:
    """Store a verified file into the shared pool and record owner ref."""
    if not paths.valid_app_id(owner_app_id):
        raise SharedPoolError(f"invalid owner app id: {owner_app_id!r}")
    digest = str(expected_sha256 or "").lower()
    dest = _blob_path(digest)
    actual_sha, size = _sha256_file(source_path)
    if actual_sha != digest:
        raise SharedPoolError(
            f"digest mismatch for {source_path}: expected {digest}, got {actual_sha}"
        )

    with _LOCK:
        deduplicated = False
        os.makedirs(os.path.dirname(dest), exist_ok=True)
        if os.path.isfile(dest) and not os.path.islink(dest):
            existing_sha, existing_size = _sha256_file(dest)
            if existing_sha == digest and existing_size == size:
                deduplicated = True
        if not deduplicated:
            fd, tmp = tempfile.mkstemp(prefix=".blob.", dir=os.path.dirname(dest))
            try:
                with open(source_path, "rb") as src, os.fdopen(fd, "wb") as out:
                    shutil.copyfileobj(src, out, 1 << 20)
                    out.flush()
                    os.fsync(out.fileno())
                os.chmod(tmp, 0o444)
                os.replace(tmp, dest)
                tmp = None
                durability.fsync_dir(os.path.dirname(dest))
            finally:
                if tmp and os.path.exists(tmp):
                    os.unlink(tmp)

        blobs = _load_refs()
        entry = blobs.get(digest) or {"size": size, "kind": kind, "owners": []}
        owners = set(entry.get("owners") or ())
        owners.add(owner_app_id)
        entry["size"] = size
        entry["kind"] = kind
        if filename:
            entry["filename"] = filename
        entry["owners"] = sorted(owners)
        blobs[digest] = entry
        _save_refs(blobs)
        return {
            "sha256": digest,
            "path": dest,
            "size": size,
            "deduplicated": deduplicated,
            "owners": entry["owners"],
        }


def resolve(expected_sha256: str) -> str | None:
    """Return verified pool blob path if present, else None."""
    digest = str(expected_sha256 or "").lower()
    if not _SHA256_RE.fullmatch(digest):
        return None
    dest = _blob_path(digest)
    if not os.path.isfile(dest) or os.path.islink(dest):
        return None
    return dest


def release_owner(owner_app_id: str) -> int:
    """Drop all pool references owned by ``owner_app_id``. Returns count updated."""
    if not paths.valid_app_id(owner_app_id):
        return 0
    with _LOCK:
        blobs = _load_refs()
        changed = 0
        for entry in blobs.values():
            owners = entry.get("owners") or []
            if owner_app_id in owners:
                entry["owners"] = [o for o in owners if o != owner_app_id]
                changed += 1
        if changed:
            _save_refs(blobs)
        return changed


def _scan_disk_blobs() -> dict[str, tuple[str, int]]:
    base = os.path.join(_pool_root(), "sha256")
    found: dict[str, tuple[str, int]] = {}
    if not os.path.isdir(base):
        return found
    for dirpath, _dirnames, filenames in os.walk(base, followlinks=False):
        for fname in filenames:
            if not _SHA256_RE.fullmatch(fname):
                continue
            full = os.path.join(dirpath, fname)
            try:
                st = os.lstat(full)
                if stat.S_ISREG(st.st_mode):
                    found[fname] = (full, max(0, st.st_size))
            except OSError:
                continue
    return found


def stats() -> dict[str, Any]:
    with _LOCK:
        blobs = _load_refs()
        disk = _scan_disk_blobs()
        referenced = 0
        unreferenced = 0
        total_bytes = 0
        unreferenced_bytes = 0
        for digest, (_path, size) in disk.items():
            total_bytes += size
            owners = (blobs.get(digest) or {}).get("owners") or []
            if owners:
                referenced += 1
            else:
                unreferenced += 1
                unreferenced_bytes += size
        return {
            "blob_count": len(disk),
            "referenced_blobs": referenced,
            "unreferenced_blobs": unreferenced,
            "total_bytes": total_bytes,
            "reclaimable_bytes": unreferenced_bytes,
        }


def gc() -> dict[str, Any]:
    """Remove all blobs with zero active owners and compact refs.json."""
    with _LOCK:
        blobs = _load_refs()
        disk = _scan_disk_blobs()
        removed = 0
        reclaimed = 0
        for digest, (full, size) in disk.items():
            owners = (blobs.get(digest) or {}).get("owners") or []
            if not owners:
                try:
                    os.chmod(full, 0o600)
                except OSError:
                    pass
                try:
                    os.unlink(full)
                    removed += 1
                    reclaimed += size
                except FileNotFoundError:
                    pass
                blobs.pop(digest, None)
        # Drop stale metadata entries whose disk blob no longer exists
        for digest in list(blobs):
            if digest not in disk or not (blobs[digest].get("owners") or []):
                blobs.pop(digest, None)
        if os.path.isdir(_pool_root()):
            _save_refs(blobs)
        after = stats()
        return {
            "removed_blobs": removed,
            "reclaimed_bytes": reclaimed,
            **after,
        }
