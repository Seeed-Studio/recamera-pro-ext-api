"""Per-app storage accounting and safe AppData backup export/import.

Allows operators to inspect exact disk usage per installed application and
export/import ``/userdata/local/appdata/<app_id>`` archives across devices
(e.g. cloning tuned configs, zones, or face galleries) with strict archive
hardening (anti zip-slip, no symlinks/hardlinks/devices, app_id binding,
atomic directory swap).
"""
from __future__ import annotations

import gzip
import io
import json
import os
import shutil
import stat
import tarfile
import tempfile
import time
from typing import Any

from . import durability, paths

BACKUP_META_NAME = ".recamera-backup.json"
BACKUP_SCHEMA_VERSION = 1
MAX_BACKUP_ARCHIVE_BYTES = 64 * 1024 * 1024
MAX_BACKUP_UNPACKED_BYTES = 128 * 1024 * 1024
MAX_BACKUP_MEMBERS = 2048


class AppDataBackupError(ValueError):
    def __init__(self, code: str, message: str):
        super().__init__(message)
        self.code = code


def _dir_bytes(path: str) -> int:
    """Measure regular-file bytes under ``path`` without following symlinks."""
    if not path or not os.path.isdir(path) or os.path.islink(path):
        return 0
    total = 0
    stack = [path]
    while stack:
        current = stack.pop()
        try:
            with os.scandir(current) as it:
                for entry in it:
                    try:
                        info = entry.stat(follow_symlinks=False)
                    except OSError:
                        continue
                    if stat.S_ISLNK(info.st_mode):
                        continue
                    if stat.S_ISREG(info.st_mode):
                        total += max(0, info.st_size)
                    elif stat.S_ISDIR(info.st_mode):
                        stack.append(entry.path)
        except OSError:
            continue
    return total


def app_storage_usage(app_id: str) -> dict[str, Any]:
    if not paths.valid_app_id(app_id):
        raise ValueError(f"invalid app id {app_id!r}")
    app_bytes = _dir_bytes(paths.app_dir(app_id))
    prev_bytes = _dir_bytes(paths.app_dir(app_id) + ".prev")
    venv_bytes = _dir_bytes(paths.venv_dir(app_id))
    appdata_bytes = _dir_bytes(paths.appdata_dir(app_id))
    return {
        "app_id": app_id,
        "app_bytes": app_bytes,
        "prev_bytes": prev_bytes,
        "venv_bytes": venv_bytes,
        "appdata_bytes": appdata_bytes,
        "total_bytes": app_bytes + prev_bytes + venv_bytes + appdata_bytes,
    }


def all_storage_usage(app_ids: list[str], *, pool_stats: dict | None = None) -> dict[str, Any]:
    items = [app_storage_usage(app_id) for app_id in app_ids if paths.valid_app_id(app_id)]
    disk_root = paths.APPS_DIR if os.path.exists(paths.APPS_DIR) else os.path.dirname(paths.APPS_DIR) or "/"
    try:
        usage = shutil.disk_usage(disk_root)
        disk = {"total_bytes": usage.total, "used_bytes": usage.used, "free_bytes": usage.free}
    except OSError:
        disk = {"total_bytes": 0, "used_bytes": 0, "free_bytes": 0}
    return {
        "apps": items,
        "apps_total_bytes": sum(item["total_bytes"] for item in items),
        "disk": disk,
        **({"shared_pool": pool_stats} if pool_stats is not None else {}),
    }


def export_appdata_archive(app_id: str) -> bytes:
    """Create a deterministic, bounded .tar.gz archive of an app's appdata dir."""
    if not paths.valid_app_id(app_id):
        raise AppDataBackupError("invalid_app_id", f"invalid app id {app_id!r}")
    root = paths.appdata_dir(app_id)
    files: list[tuple[str, str, int]] = []
    total_bytes = 0
    if os.path.isdir(root) and not os.path.islink(root):
        for dirpath, dirnames, filenames in os.walk(root, followlinks=False):
            dirnames.sort()
            filenames.sort()
            for fname in filenames:
                full = os.path.join(dirpath, fname)
                try:
                    st = os.lstat(full)
                except OSError:
                    continue
                if not stat.S_ISREG(st.st_mode):
                    continue
                rel = os.path.relpath(full, root).replace(os.sep, "/")
                if rel == BACKUP_META_NAME:
                    continue
                if len(files) >= MAX_BACKUP_MEMBERS:
                    raise AppDataBackupError("backup_too_many_files", "appdata exceeds file limit")
                total_bytes += max(0, st.st_size)
                if total_bytes > MAX_BACKUP_UNPACKED_BYTES:
                    raise AppDataBackupError("backup_too_large", "appdata exceeds export size limit")
                files.append((rel, full, st.st_mode & 0o644))

    meta = {
        "schema_version": BACKUP_SCHEMA_VERSION,
        "app_id": app_id,
        "exported_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
        "file_count": len(files),
        "payload_bytes": total_bytes,
    }
    meta_bytes = (json.dumps(meta, sort_keys=True, separators=(",", ":")) + "\n").encode("utf-8")

    tar_buf = io.BytesIO()
    with tarfile.open(fileobj=tar_buf, mode="w", format=tarfile.GNU_FORMAT) as tar:
        mi = tarfile.TarInfo(BACKUP_META_NAME)
        mi.size = len(meta_bytes)
        mi.mode = 0o644
        mi.mtime = 0
        tar.addfile(mi, io.BytesIO(meta_bytes))
        for rel, full, mode in files:
            with open(full, "rb") as src:
                payload = src.read()
            ti = tarfile.TarInfo(rel)
            ti.size = len(payload)
            ti.mode = mode or 0o644
            ti.mtime = 0
            tar.addfile(ti, io.BytesIO(payload))

    gz_buf = io.BytesIO()
    with gzip.GzipFile(filename="", mode="wb", fileobj=gz_buf, mtime=0) as gz:
        gz.write(tar_buf.getvalue())
    out = gz_buf.getvalue()
    if len(out) > MAX_BACKUP_ARCHIVE_BYTES:
        raise AppDataBackupError("backup_too_large", "compressed backup exceeds size limit")
    return out


def _vet_backup_member(member: tarfile.TarInfo, stage_root: str) -> str:
    name = member.name.lstrip("./") if member.name.startswith("./") else member.name
    if not name or name.startswith(("/", "\\")) or os.path.isabs(name):
        raise AppDataBackupError("unsafe_archive", f"absolute member path: {member.name!r}")
    parts = name.replace("\\", "/").split("/")
    if any(part in ("", ".", "..") for part in parts):
        raise AppDataBackupError("unsafe_archive", f"invalid member path: {member.name!r}")
    if any(any(ord(ch) < 0x20 for ch in part) for part in parts):
        raise AppDataBackupError("unsafe_archive", f"control character in path: {member.name!r}")
    if member.issym() or member.islnk() or member.isdev() or member.isfifo():
        raise AppDataBackupError("unsafe_archive", f"unsupported special member: {member.name!r}")
    if not (member.isfile() or member.isdir()):
        raise AppDataBackupError("unsafe_archive", f"unsupported member type: {member.name!r}")
    if member.mode & 0o7000:
        raise AppDataBackupError("unsafe_archive", f"unsafe permissions on {member.name!r}")
    resolved = os.path.realpath(os.path.join(stage_root, name))
    if not paths.is_within(resolved, os.path.realpath(stage_root)):
        raise AppDataBackupError("unsafe_archive", f"path traversal detected: {member.name!r}")
    return name


def import_appdata_archive(app_id: str, archive_bytes: bytes) -> dict[str, Any]:
    """Validate and atomically restore an appdata backup archive for ``app_id``."""
    if not paths.valid_app_id(app_id):
        raise AppDataBackupError("invalid_app_id", f"invalid app id {app_id!r}")
    if not archive_bytes:
        raise AppDataBackupError("empty_archive", "backup archive is empty")
    if len(archive_bytes) > MAX_BACKUP_ARCHIVE_BYTES:
        raise AppDataBackupError("backup_too_large", "backup archive exceeds size limit")

    os.makedirs(paths.APPDATA_DIR, exist_ok=True)
    stage_dir = tempfile.mkdtemp(prefix=f".{app_id}.import.", dir=paths.APPDATA_DIR)
    backup_dir = None
    dest_dir = paths.appdata_dir(app_id)
    try:
        try:
            tar_ctx = tarfile.open(fileobj=io.BytesIO(archive_bytes), mode="r:gz")
        except (tarfile.TarError, OSError, EOFError) as exc:
            raise AppDataBackupError("invalid_archive", f"invalid tar.gz archive: {exc}") from exc

        meta = None
        restored_files = 0
        total_bytes = 0
        seen_names: set[str] = set()
        with tar_ctx as tar:
            count = 0
            for member in tar:
                count += 1
                if count > MAX_BACKUP_MEMBERS + 1:
                    raise AppDataBackupError("backup_too_many_files", "archive has too many members")
                rel = _vet_backup_member(member, stage_dir)
                if rel in seen_names:
                    raise AppDataBackupError("unsafe_archive", f"duplicate member {rel!r}")
                seen_names.add(rel)
                if member.isdir():
                    if rel != BACKUP_META_NAME:
                        os.makedirs(os.path.join(stage_dir, rel), exist_ok=True)
                    continue
                total_bytes += max(0, member.size)
                if total_bytes > MAX_BACKUP_UNPACKED_BYTES:
                    raise AppDataBackupError("backup_too_large", "unpacked backup exceeds size limit")
                src = tar.extractfile(member)
                if src is None:
                    raise AppDataBackupError("invalid_archive", f"unreadable member {rel!r}")
                with src:
                    raw = src.read(MAX_BACKUP_UNPACKED_BYTES + 1)
                if len(raw) != member.size:
                    raise AppDataBackupError("invalid_archive", f"truncated member {rel!r}")
                if rel == BACKUP_META_NAME:
                    try:
                        meta = json.loads(raw.decode("utf-8"))
                    except (UnicodeDecodeError, ValueError) as exc:
                        raise AppDataBackupError("invalid_metadata", "invalid backup metadata JSON") from exc
                    continue
                if rel == "config.json":
                    try:
                        parsed_cfg = json.loads(raw.decode("utf-8"))
                    except (UnicodeDecodeError, ValueError) as exc:
                        raise AppDataBackupError("invalid_config", "config.json in backup is not valid JSON") from exc
                    if not isinstance(parsed_cfg, dict):
                        raise AppDataBackupError("invalid_config", "config.json in backup must be a JSON object")
                target = os.path.join(stage_dir, rel)
                os.makedirs(os.path.dirname(target) or stage_dir, exist_ok=True)
                with open(target, "wb") as out:
                    out.write(raw)
                    out.flush()
                    os.fsync(out.fileno())
                os.chmod(target, 0o600 if rel == "config.json" else 0o644)
                restored_files += 1

        if not isinstance(meta, dict) or meta.get("schema_version") != BACKUP_SCHEMA_VERSION:
            raise AppDataBackupError("invalid_metadata", "missing or unsupported backup metadata")
        if meta.get("app_id") != app_id:
            raise AppDataBackupError(
                "app_id_mismatch",
                f"backup belongs to {meta.get('app_id')!r}, not {app_id!r}",
            )

        if os.path.exists(dest_dir):
            backup_dir = f"{dest_dir}.import-bak.{os.getpid()}"
            shutil.rmtree(backup_dir, ignore_errors=True)
            os.rename(dest_dir, backup_dir)
        try:
            os.rename(stage_dir, dest_dir)
            stage_dir = None
            durability.fsync_dir(paths.APPDATA_DIR)
        except BaseException:
            if backup_dir and os.path.exists(backup_dir) and not os.path.exists(dest_dir):
                os.rename(backup_dir, dest_dir)
                durability.fsync_dir(paths.APPDATA_DIR)
            raise
        if backup_dir and os.path.exists(backup_dir):
            shutil.rmtree(backup_dir, ignore_errors=True)
        return {
            "app_id": app_id,
            "restored": True,
            "file_count": restored_files,
            "payload_bytes": total_bytes,
            "exported_at": meta.get("exported_at"),
        }
    finally:
        if stage_dir and os.path.isdir(stage_dir):
            shutil.rmtree(stage_dir, ignore_errors=True)
