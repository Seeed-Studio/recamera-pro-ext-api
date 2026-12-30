"""Bounded, short-TTL local cache for store package retries and Range resume.

Kept strictly separate from ``uploads/`` so single-use upload staging invariants
and quotas remain unchanged. Every restored package is re-hashed against the
catalog digest before re-entering the normal authenticated preflight/install
pipeline, so cached bytes can never bypass signature or manifest verification.
"""
from __future__ import annotations

import hashlib
import json
import os
import re
import shutil
import threading
import time

from . import paths


_HASH = re.compile(r"[0-9a-f]{64}\Z")
_CACHE_LOCK = threading.RLock()
_CHUNK = 64 * 1024


def _valid_hash(digest: str) -> str:
    if not isinstance(digest, str) or not _HASH.fullmatch(digest):
        raise ValueError("invalid package sha256")
    return digest


def _complete_root() -> str:
    return os.path.join(paths.store_cache_dir(), "complete")


def _partial_root() -> str:
    return os.path.join(paths.store_cache_dir(), "partial")


def _ensure_roots() -> tuple[str, str]:
    paths.ensure_store_cache()
    complete = _complete_root()
    partial = _partial_root()
    os.makedirs(complete, mode=0o700, exist_ok=True)
    os.makedirs(partial, mode=0o700, exist_ok=True)
    return complete, partial


def _sha256(path: str) -> str:
    digest = hashlib.sha256()
    with open(path, "rb") as stream:
        while True:
            chunk = stream.read(_CHUNK)
            if not chunk:
                break
            digest.update(chunk)
    return digest.hexdigest()


def _remove(path: str) -> None:
    try:
        if os.path.islink(path) or not os.path.isdir(path):
            os.unlink(path)
        else:
            shutil.rmtree(path)
    except OSError:
        pass


def _entry_size(path: str) -> int:
    try:
        if os.path.islink(path):
            return 0
        if os.path.isfile(path):
            return max(0, os.path.getsize(path))
        if os.path.isdir(path):
            total = 0
            for entry in os.scandir(path):
                if not entry.is_symlink() and entry.is_file(follow_symlinks=False):
                    total += max(0, entry.stat(follow_symlinks=False).st_size)
            return total
    except OSError:
        pass
    return 0


def _entry_mtime(path: str) -> float:
    try:
        meta_path = os.path.join(path, "meta.json") if os.path.isdir(path) else None
        if meta_path and os.path.isfile(meta_path) and not os.path.islink(meta_path):
            with open(meta_path, "r", encoding="utf-8") as handle:
                data = json.load(handle)
            ts = data.get("updated_at")
            if isinstance(ts, (int, float)) and not isinstance(ts, bool):
                return float(ts)
    except (OSError, ValueError):
        pass
    try:
        return os.stat(path, follow_symlinks=False).st_mtime
    except OSError:
        return 0.0


def _collect_entries() -> list[dict]:
    entries = []
    for kind, root in (("complete", _complete_root()), ("partial", _partial_root())):
        if not os.path.isdir(root) or os.path.islink(root):
            continue
        try:
            children = list(os.scandir(root))
        except OSError:
            continue
        for item in children:
            name = item.name
            path = item.path
            if item.is_symlink():
                _remove(path)
                continue
            if kind == "complete":
                if not _HASH.fullmatch(name) or not item.is_dir(follow_symlinks=False):
                    _remove(path)
                    continue
                digest = name
            else:
                if not name.endswith(".part") or not _HASH.fullmatch(name[:-5]) or not item.is_file(follow_symlinks=False):
                    _remove(path)
                    continue
                digest = name[:-5]
            entries.append({
                "kind": kind,
                "sha256": digest,
                "path": path,
                "size": _entry_size(path),
                "mtime": _entry_mtime(path),
            })
    return entries


def gc(*, now: float | None = None, keep_sha256: str | None = None) -> None:
    """Enforce TTL, max entries, and max total byte caps on store-cache."""
    with _CACHE_LOCK:
        now = time.time() if now is None else float(now)
        ttl = max(0, int(paths.STORE_CACHE_TTL_SEC))
        max_entries = max(1, int(paths.STORE_CACHE_MAX_ENTRIES))
        max_bytes = max(0, int(paths.STORE_CACHE_MAX_BYTES))
        entries = _collect_entries()
        live = []
        for entry in entries:
            if ttl == 0 or (now - entry["mtime"]) > ttl:
                _remove(entry["path"])
            else:
                live.append(entry)
        # Evict oldest first (prefer keeping the requested sha256 if any).
        live.sort(key=lambda e: (e["sha256"] == keep_sha256, e["mtime"]))
        total_bytes = sum(e["size"] for e in live)
        while live and (len(live) > max_entries or total_bytes > max_bytes):
            victim = live.pop(0)
            if victim["sha256"] == keep_sha256 and len(live) > 0:
                # Try evicting another entry before the caller's target.
                other = live.pop(0)
                _remove(other["path"])
                total_bytes -= other["size"]
                live.insert(0, victim)
                continue
            _remove(victim["path"])
            total_bytes -= victim["size"]


def evict_for_space(needed_bytes: int, *, keep_sha256: str | None = None) -> None:
    """Yield cached bytes when free space on APPSTAGE_DIR is tight."""
    with _CACHE_LOCK:
        gc(keep_sha256=keep_sha256)
        root = paths.store_cache_dir()
        if not os.path.isdir(root):
            return
        needed = max(0, int(needed_bytes))
        min_free = max(0, int(paths.MIN_UPLOAD_FREE_BYTES))
        entries = _collect_entries()
        entries.sort(key=lambda e: (e["sha256"] == keep_sha256, e["mtime"]))
        for entry in entries:
            try:
                free = shutil.disk_usage(root).free
            except OSError:
                return
            if free - needed >= min_free:
                return
            _remove(entry["path"])


def _link_or_copy(source: str, destination: str) -> None:
    """Create destination with mode 0600, preferring a zero-copy hardlink."""
    try:
        os.link(source, destination)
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
            shutil.copyfileobj(inp, out, _CHUNK)
            out.flush()
            os.fsync(out.fileno())
    except BaseException:
        _remove(destination)
        raise


def store_complete(sha256: str, package_path: str, *,
                   app_id: str, version: str, filename: str, size: int) -> bool:
    """Cache a verified complete package for fast retry if installation fails.

    Best-effort: returns False without raising if bytes do not match ``sha256``
    or if storage budgets cannot accommodate the cache entry.
    """
    digest = _valid_hash(sha256)
    with _CACHE_LOCK:
        try:
            if (os.path.islink(package_path) or not os.path.isfile(package_path)
                    or os.path.getsize(package_path) != size):
                return False
            if _sha256(package_path) != digest:
                return False
            complete_root, _ = _ensure_roots()
            gc(keep_sha256=digest)
            if size > int(paths.STORE_CACHE_MAX_BYTES):
                return False
            evict_for_space(0, keep_sha256=digest)
            target_dir = os.path.join(complete_root, digest)
            _remove(target_dir)
            tmp_dir = os.path.join(complete_root, f".{digest}.{os.getpid()}.tmp")
            _remove(tmp_dir)
            os.makedirs(tmp_dir, mode=0o700, exist_ok=True)
            try:
                _link_or_copy(package_path, os.path.join(tmp_dir, "package.tar.gz"))
                meta = {
                    "schema_version": 1,
                    "app_id": app_id,
                    "version": version,
                    "filename": filename,
                    "size": size,
                    "sha256": digest,
                    "updated_at": time.time(),
                }
                meta_path = os.path.join(tmp_dir, "meta.json")
                fd = os.open(meta_path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
                with os.fdopen(fd, "w", encoding="utf-8") as handle:
                    json.dump(meta, handle, separators=(",", ":"))
                    handle.flush()
                    os.fsync(handle.fileno())
                os.replace(tmp_dir, target_dir)
                tmp_dir = None
            finally:
                if tmp_dir:
                    _remove(tmp_dir)
            # Clean any leftover partial file for this digest now that complete exists.
            discard_partial(digest)
            gc(keep_sha256=digest)
            return os.path.isdir(target_dir)
        except OSError:
            return False


def restore_verified(sha256: str, expected_size: int, expected_signature: str,
                     package_path: str, signature_path: str) -> bool:
    """Restore a cached package into staging after re-verifying size & SHA-256."""
    digest = _valid_hash(sha256)
    with _CACHE_LOCK:
        gc(keep_sha256=digest)
        entry_dir = os.path.join(_complete_root(), digest)
        cached_pkg = os.path.join(entry_dir, "package.tar.gz")
        if (os.path.islink(entry_dir) or not os.path.isdir(entry_dir)
                or os.path.islink(cached_pkg) or not os.path.isfile(cached_pkg)):
            return False
        try:
            if os.path.getsize(cached_pkg) != expected_size or _sha256(cached_pkg) != digest:
                _remove(entry_dir)
                return False
            _link_or_copy(cached_pkg, package_path)
            sig_bytes = (expected_signature.strip() + "\n").encode("ascii")
            flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_NOFOLLOW", 0)
            fd = os.open(signature_path, flags, 0o600)
            try:
                with os.fdopen(fd, "wb") as handle:
                    handle.write(sig_bytes)
                    handle.flush()
                    os.fsync(handle.fileno())
            except BaseException:
                _remove(signature_path)
                _remove(package_path)
                raise
            # Touch mtime so LRU retains actively retried entry.
            meta_path = os.path.join(entry_dir, "meta.json")
            if os.path.isfile(meta_path) and not os.path.islink(meta_path):
                try:
                    with open(meta_path, "r", encoding="utf-8") as handle:
                        meta = json.load(handle)
                    meta["updated_at"] = time.time()
                    with open(meta_path, "w", encoding="utf-8") as handle:
                        json.dump(meta, handle, separators=(",", ":"))
                except (OSError, ValueError):
                    pass
            return True
        except OSError:
            _remove(package_path)
            _remove(signature_path)
            return False


def partial_path(sha256: str) -> str:
    """Return the private path for resumable partial downloads of ``sha256``."""
    digest = _valid_hash(sha256)
    with _CACHE_LOCK:
        _, partial_root = _ensure_roots()
        gc(keep_sha256=digest)
        path = os.path.join(partial_root, f"{digest}.part")
        if os.path.islink(path):
            _remove(path)
        return path


def discard_partial(sha256: str) -> None:
    digest = _valid_hash(sha256)
    with _CACHE_LOCK:
        _remove(os.path.join(_partial_root(), f"{digest}.part"))


def discard_complete(sha256: str) -> None:
    digest = _valid_hash(sha256)
    with _CACHE_LOCK:
        _remove(os.path.join(_complete_root(), digest))


def discard(sha256: str) -> None:
    """Remove both complete and partial cache entries for ``sha256``."""
    digest = _valid_hash(sha256)
    with _CACHE_LOCK:
        _remove(os.path.join(_complete_root(), digest))
        _remove(os.path.join(_partial_root(), f"{digest}.part"))
