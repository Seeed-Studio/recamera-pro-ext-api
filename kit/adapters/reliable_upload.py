"""Crash-safe, bounded, persistent upload queue for alerts with optional media.

Designed as a reusable L0 adapter for third-party reCamera Pro apps that need
reliable store-and-forward delivery of structured events and binary attachments
(such as alert-frame JPEG snapshots) across network outages and power loss:

  * **Atomic disk persistence**: temporary files (``0o600``) + ``fsync`` +
    atomic ``os.replace`` + directory ``fsync`` commit barrier.  Both metadata
    JSON and optional binary attachment carry SHA-256 checksums computed from a
    private immutable snapshot.  Verified corrupt records are quarantined into
    bounded ``corrupt/`` storage while recoverable OS I/O errors preserve
    pending alerts intact.
  * **Bounded quota with priority eviction**: enforces ``max_bytes`` (default
    256 MiB) and ``max_items`` (default 5000), including unreclaimed cleanup
    bytes.  When full, evicts lowest-priority oldest entries first; an incoming
    lower-priority item never evicts a strictly higher-priority alert or an
    in-flight item.
  * **Pluggable delivery + per-record exponential backoff**: accepts any
    ``sender(item)`` callable with per-record exponential backoff + jitter so
    one failing alert never starves the remaining backlog, and separates
    delivery acknowledgement from local file retirement so metadata unlink
    failures never trigger duplicate sends within a process lifetime.
  * **No dirty state**: failed deliveries never remove on-disk records; atomic
    cleanup runs only after ``sender(item)`` succeeds.
"""
from __future__ import annotations

import errno
import hashlib
import json
import math
import os
import random
import stat
import threading
import time
import uuid
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable, Optional

from kit.config import appdata_root
from kit.diagnostics import get_logger
from kit.errors import ConfigurationError, InputValidationError, TransportError


log = get_logger("adapters.reliable_upload")

DEFAULT_MAX_BYTES = 256 * 1024 * 1024  # 256 MiB
DEFAULT_MAX_ITEMS = 5000
DEFAULT_MAX_ATTACHMENT_BYTES = 16 * 1024 * 1024  # 16 MiB
DEFAULT_MAX_QUARANTINE_BYTES = 32 * 1024 * 1024  # 32 MiB
DEFAULT_MAX_QUARANTINE_ITEMS = 200
_SCHEMA_VERSION = 1
_CORRUPT_DIRNAME = "corrupt"
_HEX_CHARS = frozenset("0123456789abcdef")


class _CorruptRecordError(ValueError):
    """Internal signal for verified format, identity, size, or SHA-256 corruption."""


def _validate_path_component(val: Any, name: str) -> str:
    if not isinstance(val, str):
        raise ConfigurationError(f"invalid {name} for upload queue path: {val!r}",
                                 operation="upload_queue.path", details={name: repr(val)})
    clean = val.strip()
    if (not clean or clean in (".", "..")
            or "/" in clean or "\\" in clean or "\x00" in clean
            or any(ord(ch) < 32 or ord(ch) == 127 for ch in clean)):
        raise ConfigurationError(f"invalid {name} for upload queue path: {val!r}",
                                 operation="upload_queue.path", details={name: repr(val)})
    return clean


def default_upload_queue_dir(app_id: str, subdir: str = "upload-queue") -> Path:
    """Return a contained persistent queue directory under ``kit.config.appdata_root()``."""
    clean_app = _validate_path_component(app_id, "app_id")
    clean_sub = _validate_path_component(subdir, "subdir")
    root = Path(appdata_root()).resolve()
    app_root = (root / clean_app).resolve()
    target = (app_root / clean_sub).resolve()
    if not app_root.is_relative_to(root) or not target.is_relative_to(app_root) or target == app_root:
        raise ConfigurationError(
            "upload queue path escapes appdata containment",
            operation="upload_queue.path",
            details={"app_id": clean_app, "subdir": clean_sub},
        )
    return target


@dataclass(frozen=True)
class UploadItem:
    """Immutable snapshot of one queued alert handed to ``sender(item)``."""

    item_id: str
    sequence: int
    priority: int
    created_at: float
    payload: dict[str, Any]
    attachment: Optional[bytes] = None
    attachment_name: Optional[str] = None
    attachment_content_type: Optional[str] = None
    attachment_sha256: Optional[str] = None
    attempts: int = 0


@dataclass
class _RecordIndex:
    item_id: str
    sequence: int
    priority: int
    created_at: float
    json_path: Path
    blob_path: Optional[Path]
    json_bytes: int
    attachment_bytes: int
    attachment_sha256: Optional[str]
    attempts: int = 0
    next_retry_at: float = 0.0
    retired: bool = False  # delivered or evicted; awaiting local disk unlink

    @property
    def total_bytes(self) -> int:
        return self.json_bytes + self.attachment_bytes


def _validate_json_value(value: Any, *, depth: int = 0) -> None:
    """Ensure ``value`` round-trips identically under strict canonical JSON."""
    if depth > 64:
        raise ValueError("payload nesting exceeds maximum depth")
    if value is None or isinstance(value, (bool, int, str)):
        return
    if isinstance(value, float):
        if not math.isfinite(value):
            raise ValueError("payload contains non-finite float")
        return
    if isinstance(value, dict):
        for k, v in value.items():
            if not isinstance(k, str):
                raise ValueError(f"payload dict keys must be strings, got {type(k).__name__}")
            _validate_json_value(v, depth=depth + 1)
        return
    if isinstance(value, (list, tuple)):
        for elem in value:
            _validate_json_value(elem, depth=depth + 1)
        return
    raise ValueError(f"unsupported JSON value type {type(value).__name__}")


def _canonical_json_bytes(obj: Any) -> bytes:
    return json.dumps(
        obj, ensure_ascii=True, sort_keys=True, separators=(",", ":"), allow_nan=False
    ).encode("utf-8")


def _sha256_hex(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _is_valid_sha256(value: Any) -> bool:
    return isinstance(value, str) and len(value) == 64 and all(ch in _HEX_CHARS for ch in value)


def _fsync_dir(path: Path) -> None:
    fd = os.open(path, os.O_RDONLY | os.O_DIRECTORY)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def _atomic_write_bytes(
    directory: Path,
    destination: Path,
    data: bytes,
    *,
    on_orphan: Optional[Callable[[Path, int], None]] = None,
) -> None:
    tmp = directory / f".pending-{uuid.uuid4().hex}.tmp"
    replaced = False
    try:
        fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        with os.fdopen(fd, "wb") as stream:
            stream.write(data)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(tmp, destination)
        replaced = True
    finally:
        if not replaced:
            try:
                tmp.unlink(missing_ok=True)
            except OSError:
                if on_orphan is not None:
                    on_orphan(tmp, len(data))


class ReliableUploadQueue:
    """Bounded, crash-safe persistent queue with priority eviction and retry."""

    def __init__(
        self,
        storage_dir: str | os.PathLike,
        *,
        sender: Optional[Callable[[UploadItem], Any]] = None,
        max_bytes: int = DEFAULT_MAX_BYTES,
        max_items: int = DEFAULT_MAX_ITEMS,
        max_attachment_bytes: int = DEFAULT_MAX_ATTACHMENT_BYTES,
        max_quarantine_bytes: int = DEFAULT_MAX_QUARANTINE_BYTES,
        max_quarantine_items: int = DEFAULT_MAX_QUARANTINE_ITEMS,
        base_backoff_sec: float = 1.0,
        max_backoff_sec: float = 60.0,
        jitter_ratio: float = 0.2,
        poll_interval_sec: float = 0.5,
        quarantine_corrupt: bool = True,
        verify_attachments_on_startup: bool = True,
        clock: Callable[[], float] = time.monotonic,
        wall_clock: Callable[[], float] = time.time,
        rng: Optional[random.Random] = None,
    ) -> None:
        self._validate_config(
            max_bytes=max_bytes, max_items=max_items,
            max_attachment_bytes=max_attachment_bytes,
            max_quarantine_bytes=max_quarantine_bytes,
            max_quarantine_items=max_quarantine_items,
            base_backoff_sec=base_backoff_sec, max_backoff_sec=max_backoff_sec,
            jitter_ratio=jitter_ratio, poll_interval_sec=poll_interval_sec,
        )
        self.path = Path(storage_dir)
        self.max_bytes = max_bytes
        self.max_items = max_items
        self.max_attachment_bytes = max_attachment_bytes
        self.max_quarantine_bytes = max_quarantine_bytes
        self.max_quarantine_items = max_quarantine_items
        self.base_backoff_sec = float(base_backoff_sec)
        self.max_backoff_sec = float(max_backoff_sec)
        self.jitter_ratio = float(jitter_ratio)
        self.poll_interval_sec = float(poll_interval_sec)
        self.quarantine_corrupt = bool(quarantine_corrupt)
        self._verify_attachments_on_startup = bool(verify_attachments_on_startup)
        self._clock = clock
        self._wall_clock = wall_clock
        self._rng = rng if rng is not None else random.Random()
        self._sender = sender

        self._lock = threading.RLock()
        self._cond = threading.Condition(self._lock)
        self._records: dict[str, _RecordIndex] = {}
        self._unreclaimed_blobs: dict[Path, int] = {}
        self._unreclaimed_unknown_paths: set[Path] = set()
        self._bytes = 0
        self._sequence = 0
        self._in_flight_id: Optional[str] = None

        self._enqueued = self._delivered = self._evicted = 0
        self._dropped_quota = self._failed_attempts = self._corrupt_quarantined = 0
        self._consecutive_failures = 0
        self._last_error = ""
        self._stop_event = threading.Event()
        self._worker: Optional[threading.Thread] = None

        self._prepare_directory()
        self._scan_existing()

    @staticmethod
    def _validate_config(**kw: Any) -> None:
        for name in ("max_bytes", "max_items", "max_attachment_bytes"):
            val = kw[name]
            if isinstance(val, bool) or not isinstance(val, int) or val < 1:
                raise ConfigurationError(f"{name} must be a positive integer", operation="upload_queue.init")
        for name in ("max_quarantine_bytes", "max_quarantine_items"):
            val = kw[name]
            if isinstance(val, bool) or not isinstance(val, int) or val < 0:
                raise ConfigurationError(f"{name} must be a non-negative integer", operation="upload_queue.init")
        for name in ("base_backoff_sec", "max_backoff_sec", "poll_interval_sec"):
            val = kw[name]
            if isinstance(val, bool) or not isinstance(val, (int, float)) or not math.isfinite(val) or val <= 0:
                raise ConfigurationError(f"{name} must be a positive finite number", operation="upload_queue.init")
        if kw["base_backoff_sec"] > kw["max_backoff_sec"]:
            raise ConfigurationError("base_backoff_sec must not exceed max_backoff_sec", operation="upload_queue.init")
        jr = kw["jitter_ratio"]
        if isinstance(jr, bool) or not isinstance(jr, (int, float)) or not math.isfinite(jr) or not 0.0 <= jr <= 1.0:
            raise ConfigurationError("jitter_ratio must be in [0.0, 1.0]", operation="upload_queue.init")

    def _prepare_directory(self) -> None:
        if self.path.is_symlink():
            raise ConfigurationError(f"upload queue directory must not be a symlink: {self.path}",
                                     operation="upload_queue.init")
        missing: list[Path] = []
        ancestor = self.path
        while not ancestor.exists():
            missing.append(ancestor)
            if ancestor.parent == ancestor:
                break
            ancestor = ancestor.parent
        if self.path.exists() and not self.path.is_dir():
            raise ConfigurationError(f"upload queue path is not a directory: {self.path}",
                                     operation="upload_queue.init")
        self.path.mkdir(parents=True, exist_ok=True, mode=0o700)
        for directory in missing:
            os.chmod(directory, 0o700)
        os.chmod(self.path, 0o700)
        _fsync_dir(self.path)
        for directory in missing:
            if directory.parent.exists():
                _fsync_dir(directory.parent)

    @staticmethod
    def _stem(sequence: int, item_id: str) -> str:
        return f"{sequence:020d}-{item_id}"

    def _safe_quarantine_dir(self, *, create: bool = False) -> Optional[Path]:
        qdir = self.path / _CORRUPT_DIRNAME
        try:
            st = qdir.lstat()
        except FileNotFoundError:
            if not create:
                return None
            try:
                qdir.mkdir(mode=0o700)
                os.chmod(qdir, 0o700)
                return qdir
            except OSError:
                return None
        except OSError:
            return None
        if stat.S_ISLNK(st.st_mode) or not stat.S_ISDIR(st.st_mode):
            log.warning("refusing to use non-directory or symlinked quarantine path %s", qdir)
            return None
        return qdir

    def _quarantine_dir_bytes(self) -> int:
        qdir = self._safe_quarantine_dir(create=False)
        if qdir is None:
            return 0
        total = 0
        try:
            for entry in qdir.iterdir():
                try:
                    st = entry.lstat()
                    if stat.S_ISREG(st.st_mode):
                        total += st.st_size
                except OSError:
                    pass
        except OSError:
            pass
        return total

    def _prune_quarantine(self) -> None:
        qdir = self._safe_quarantine_dir(create=False)
        if qdir is None:
            return
        entries: list[tuple[float, str, int, Path]] = []
        total_bytes = 0
        for entry in qdir.iterdir():
            try:
                st = entry.lstat()
                if stat.S_ISREG(st.st_mode):
                    entries.append((st.st_mtime, entry.name, st.st_size, entry))
                    total_bytes += st.st_size
                else:
                    # Remove unexpected symlinks / non-regular entries inside corrupt/.
                    entry.unlink(missing_ok=True)
            except OSError:
                pass
        if total_bytes <= self.max_quarantine_bytes and len(entries) <= self.max_quarantine_items:
            return
        entries.sort(key=lambda t: (t[0], t[1]))
        remaining_count = len(entries)
        for _mtime, _name, size, entry in entries:
            if total_bytes <= self.max_quarantine_bytes and remaining_count <= self.max_quarantine_items:
                break
            try:
                entry.unlink(missing_ok=True)
                total_bytes = max(0, total_bytes - size)
                remaining_count -= 1
            except OSError:
                pass

    def _quarantine_file(self, target: Path, reason: str) -> bool:
        """Move a verified-corrupt file into bounded ``corrupt/`` (or unlink)."""
        log.warning("quarantining corrupt upload queue entry %s (%s)", target.name, reason)
        try:
            st = target.lstat()
        except FileNotFoundError:
            return True
        except OSError as exc:
            log.warning("could not stat corrupt file %s: %s", target.name, exc)
            return False

        is_reg = stat.S_ISREG(st.st_mode)
        size = st.st_size if is_reg else 0
        qdir = self._safe_quarantine_dir(create=True) if (
            self.quarantine_corrupt
            and is_reg
            and self.max_quarantine_bytes > 0
            and self.max_quarantine_items > 0
            and size <= self.max_quarantine_bytes
        ) else None

        if qdir is None:
            try:
                if stat.S_ISDIR(st.st_mode):
                    return False
                target.unlink(missing_ok=True)
                self._corrupt_quarantined += 1
                return True
            except OSError as exc:
                log.warning("could not unlink corrupt file %s: %s", target.name, exc)
                return False

        try:
            dest = qdir / target.name
            if dest.exists():
                dest = qdir / f"{target.name}.{uuid.uuid4().hex[:8]}"
            os.replace(target, dest)
            self._corrupt_quarantined += 1
            self._prune_quarantine()
            return True
        except OSError as exc:
            log.warning("could not quarantine corrupt file %s: %s", target.name, exc)
            return False

    def _parse_and_verify_json(
        self, json_path: Path, *, verify_blob: bool
    ) -> tuple[_RecordIndex, dict[str, Any], Optional[bytes]]:
        """Validate a queued record; raises _CorruptRecordError on corruption, OSError on IO fault.

        Note: structural format validation intentionally does NOT reject
        previously accepted records when ``max_attachment_bytes`` is lowered
        across restarts.
        """
        st = json_path.lstat()
        if not stat.S_ISREG(st.st_mode):
            raise _CorruptRecordError("json entry is not a regular file")
        raw = json_path.read_bytes()
        try:
            envelope = json.loads(raw.decode("utf-8"))
        except (UnicodeDecodeError, ValueError, RecursionError) as exc:
            raise _CorruptRecordError(f"malformed JSON: {exc}") from exc
        if not isinstance(envelope, dict) or type(envelope.get("version")) is not int or envelope["version"] != _SCHEMA_VERSION:
            raise _CorruptRecordError("unsupported envelope")
        expected_sha, meta = envelope.get("sha256"), envelope.get("meta")
        if not _is_valid_sha256(expected_sha) or not isinstance(meta, dict):
            raise _CorruptRecordError("invalid envelope checksum or meta")
        try:
            if _sha256_hex(_canonical_json_bytes(meta)) != expected_sha:
                raise _CorruptRecordError("metadata SHA-256 mismatch")
        except (TypeError, ValueError, RecursionError) as exc:
            raise _CorruptRecordError(f"non-canonical metadata: {exc}") from exc

        item_id, sequence, priority = meta.get("item_id"), meta.get("sequence"), meta.get("priority")
        created_at, payload = meta.get("created_at"), meta.get("payload")
        try:
            valid_uuid = isinstance(item_id, str) and bool(item_id) and str(uuid.UUID(item_id)) == item_id
        except ValueError:
            valid_uuid = False
        if not valid_uuid:
            raise _CorruptRecordError("invalid item_id")
        if type(sequence) is not int or not 0 < sequence < 10 ** 20 or type(priority) is not int:
            raise _CorruptRecordError("invalid sequence or priority")
        if type(created_at) not in (int, float) or not math.isfinite(created_at) or not isinstance(payload, dict):
            raise _CorruptRecordError("invalid timestamp or payload")
        expected_stem = self._stem(sequence, item_id)
        if json_path.name != f"{expected_stem}.json":
            raise _CorruptRecordError("filename does not match metadata identity")

        att_file, att_size, att_sha = meta.get("attachment_file"), meta.get("attachment_size", 0), meta.get("attachment_sha256")
        blob_path: Optional[Path] = None
        blob_bytes: Optional[bytes] = None
        if att_file is not None:
            if att_file != f"{expected_stem}.blob" or type(att_size) is not int or att_size < 0 or not _is_valid_sha256(att_sha):
                raise _CorruptRecordError("invalid attachment metadata")
            blob_path = self.path / att_file
            try:
                bst = blob_path.lstat()
            except FileNotFoundError as exc:
                raise _CorruptRecordError("referenced attachment file missing") from exc
            if not stat.S_ISREG(bst.st_mode) or bst.st_size != att_size:
                raise _CorruptRecordError("attachment file invalid or size mismatch")
            if verify_blob:
                blob_bytes = blob_path.read_bytes()
                if len(blob_bytes) != att_size or _sha256_hex(blob_bytes) != att_sha:
                    raise _CorruptRecordError("attachment SHA-256 mismatch")
        elif att_size != 0 or att_sha is not None:
            raise _CorruptRecordError("unexpected attachment fields without attachment_file")

        index = _RecordIndex(
            item_id=item_id, sequence=sequence, priority=priority, created_at=float(created_at),
            json_path=json_path, blob_path=blob_path, json_bytes=len(raw),
            attachment_bytes=att_size if blob_path is not None else 0, attachment_sha256=att_sha,
        )
        return index, meta, blob_bytes

    def _scan_existing(self) -> None:
        referenced_blobs: set[str] = set()
        blob_entries: list[Path] = []
        dirty_dir = False

        for entry in sorted(self.path.iterdir(), key=lambda p: p.name):
            name = entry.name
            if name == _CORRUPT_DIRNAME:
                if entry.is_symlink():
                    log.warning("ignoring symlinked quarantine path %s", entry)
                continue
            if name.startswith(".pending-") and name.endswith(".tmp"):
                try:
                    entry.unlink(missing_ok=True)
                    dirty_dir = True
                except OSError:
                    self._track_unreclaimed_file_locked(entry)
                continue
            if name.endswith(".blob"):
                blob_entries.append(entry)
                continue
            if not name.endswith(".json"):
                if self._quarantine_file(entry, "unexpected file in queue directory"):
                    dirty_dir = True
                else:
                    self._track_unreclaimed_file_locked(entry)
                continue
            try:
                index, _meta, _blob = self._parse_and_verify_json(
                    entry, verify_blob=self._verify_attachments_on_startup
                )
            except _CorruptRecordError as exc:
                if not self._quarantine_file(entry, str(exc)):
                    self._track_unreclaimed_file_locked(entry)
                paired_blob = self.path / f"{name[:-5]}.blob"
                if paired_blob.exists() or paired_blob.is_symlink():
                    if not self._quarantine_file(paired_blob, "paired with corrupt json"):
                        self._track_unreclaimed_file_locked(paired_blob)
                dirty_dir = True
                continue
            except OSError as exc:
                raise TransportError(
                    f"storage I/O error while scanning upload queue entry {name}: {exc}",
                    operation="upload_queue.scan",
                    retryable=True,
                ) from exc

            if index.item_id in self._records:
                if not self._quarantine_file(entry, "duplicate item_id"):
                    self._track_unreclaimed_file_locked(entry)
                if index.blob_path is not None and index.blob_path.exists():
                    if not self._quarantine_file(index.blob_path, "duplicate item_id blob"):
                        self._track_unreclaimed_file_locked(index.blob_path, index.attachment_bytes)
                dirty_dir = True
                continue

            if index.blob_path is not None:
                referenced_blobs.add(index.blob_path.name)
            try:
                os.chmod(index.json_path, 0o600)
                if index.blob_path is not None:
                    os.chmod(index.blob_path, 0o600)
            except OSError:
                pass
            self._records[index.item_id] = index
            self._bytes += index.total_bytes
            self._sequence = max(self._sequence, index.sequence)

        for blob in blob_entries:
            if blob.name not in referenced_blobs and (blob.exists() or blob.is_symlink()):
                if self._quarantine_file(blob, "orphan attachment without json"):
                    dirty_dir = True
                else:
                    self._track_unreclaimed_file_locked(blob)

        self._prune_quarantine()

        if len(self._records) > self.max_items or self._occupied_bytes_locked() > self.max_bytes:
            for victim in sorted(self._records.values(), key=lambda r: (r.priority, r.sequence)):
                if len(self._records) <= self.max_items and self._occupied_bytes_locked() <= self.max_bytes:
                    break
                if self._delete_record_locked(victim, sync=False):
                    self._evicted += 1
                    dirty_dir = True
                    # If the attachment blob could not be unlinked, stop eviction so
                    # unfreed low-priority bytes never push eviction onto higher-priority alerts.
                    if victim.blob_path is not None and victim.blob_path in self._unreclaimed_blobs:
                        break
                else:
                    # Stop eviction on first failure: NEVER skip an unremovable
                    # lower-priority record to delete a higher-priority alert.
                    victim.retired = True
                    victim.next_retry_at = self._clock() + self._compute_backoff(1)
                    self._evicted += 1
                    break

        if dirty_dir:
            _fsync_dir(self.path)

    def _track_unreclaimed_file_locked(self, path: Path, known_size: Optional[int] = None) -> None:
        if known_size is not None:
            self._unreclaimed_blobs[path] = max(0, int(known_size))
            self._unreclaimed_unknown_paths.discard(path)
            return
        try:
            st = path.lstat()
            self._unreclaimed_blobs[path] = st.st_size if stat.S_ISREG(st.st_mode) else 0
            self._unreclaimed_unknown_paths.discard(path)
        except FileNotFoundError:
            self._unreclaimed_blobs.pop(path, None)
            self._unreclaimed_unknown_paths.discard(path)
        except OSError:
            self._unreclaimed_unknown_paths.add(path)

    def _unreclaimed_bytes_locked(self) -> int:
        return sum(self._unreclaimed_blobs.values())

    def _occupied_bytes_locked(self) -> int:
        return self._bytes + self._unreclaimed_bytes_locked()

    def _retry_unreclaimed_blobs_locked(self) -> bool:
        if not self._unreclaimed_blobs and not self._unreclaimed_unknown_paths:
            return False
        reclaimed = False
        for residual_path in list(self._unreclaimed_blobs):
            try:
                residual_path.unlink(missing_ok=True)
                self._unreclaimed_blobs.pop(residual_path, None)
                reclaimed = True
            except OSError:
                pass
        for unknown_path in list(self._unreclaimed_unknown_paths):
            try:
                unknown_path.unlink(missing_ok=True)
                self._unreclaimed_unknown_paths.discard(unknown_path)
                self._unreclaimed_blobs.pop(unknown_path, None)
                reclaimed = True
            except OSError:
                try:
                    st = unknown_path.lstat()
                    self._unreclaimed_blobs[unknown_path] = st.st_size if stat.S_ISREG(st.st_mode) else 0
                    self._unreclaimed_unknown_paths.discard(unknown_path)
                except FileNotFoundError:
                    self._unreclaimed_unknown_paths.discard(unknown_path)
                except OSError:
                    pass
        return reclaimed

    def _delete_record_locked(self, record: _RecordIndex, *, sync: bool = True) -> bool:
        """Delete a record (.json commit marker first, then .blob).

        If .json unlink fails, keeps the record in `_records` and returns False.
        If .json unlink succeeds but .blob unlink fails, removes the record from
        `_records` while retaining the blob's bytes in `_unreclaimed_blobs` so
        physical disk quota accounting stays accurate.
        """
        try:
            record.json_path.unlink(missing_ok=True)
        except OSError as exc:
            log.warning("failed to unlink queue metadata %s: %s", record.json_path.name, exc)
            return False

        if record.blob_path is not None:
            try:
                record.blob_path.unlink(missing_ok=True)
                self._unreclaimed_blobs.pop(record.blob_path, None)
            except OSError as exc:
                log.warning("failed to unlink queue attachment %s: %s", record.blob_path.name, exc)
                self._unreclaimed_blobs[record.blob_path] = record.attachment_bytes

        removed = self._records.pop(record.item_id, None)
        if removed is not None:
            self._bytes = max(0, self._bytes - removed.total_bytes)
        if sync:
            try:
                _fsync_dir(self.path)
            except OSError as exc:
                log.warning("dir fsync after delete failed: %s", exc)
        return True

    # -- Enqueue with priority eviction -------------------------------------- #
    def _validate_enqueue_inputs(
        self,
        payload: dict[str, Any],
        attachment: Optional[bytes | bytearray | memoryview],
        attachment_name: Optional[str],
        attachment_content_type: Optional[str],
        priority: int,
    ) -> tuple[dict[str, Any], Optional[bytes]]:
        if not isinstance(payload, dict):
            raise InputValidationError("payload must be a JSON-serializable dict", operation="upload_queue.enqueue")
        if isinstance(priority, bool) or not isinstance(priority, int):
            raise InputValidationError("priority must be an integer", operation="upload_queue.enqueue")
        blob: Optional[bytes] = None
        if attachment is not None:
            if not isinstance(attachment, (bytes, bytearray, memoryview)):
                raise InputValidationError("attachment must be bytes-like or None", operation="upload_queue.enqueue")
            blob = bytes(attachment)
            if len(blob) > self.max_attachment_bytes:
                raise InputValidationError(
                    f"attachment size {len(blob)} exceeds max_attachment_bytes ({self.max_attachment_bytes})",
                    operation="upload_queue.enqueue",
                )
        for name, val in (("attachment_name", attachment_name), ("attachment_content_type", attachment_content_type)):
            if val is not None and not isinstance(val, str):
                raise InputValidationError(f"{name} must be a string or None", operation="upload_queue.enqueue")
        try:
            _validate_json_value(payload)
            # Private deep snapshot decouples checksum & persistence from caller mutations.
            snapshot = json.loads(_canonical_json_bytes(payload).decode("utf-8"))
        except (TypeError, ValueError, RecursionError) as exc:
            raise InputValidationError(f"payload is not strictly JSON-serializable: {exc}",
                                       operation="upload_queue.enqueue") from exc
        return snapshot, blob

    def _persist_files(self, json_path: Path, json_bytes: bytes,
                       blob_path: Optional[Path], blob: Optional[bytes]) -> None:
        blob_written = False
        json_written = False
        try:
            if blob is not None and blob_path is not None:
                _atomic_write_bytes(
                    self.path, blob_path, blob,
                    on_orphan=self._track_unreclaimed_file_locked,
                )
                blob_written = True
            _atomic_write_bytes(
                self.path, json_path, json_bytes,
                on_orphan=self._track_unreclaimed_file_locked,
            )
            json_written = True
            _fsync_dir(self.path)
        except OSError as exc:
            if not json_written and blob_written and blob_path is not None:
                try:
                    blob_path.unlink(missing_ok=True)
                except OSError:
                    self._track_unreclaimed_file_locked(blob_path, len(blob or b""))
            elif json_written:
                try:
                    json_path.unlink(missing_ok=True)
                except OSError:
                    self._track_unreclaimed_file_locked(json_path, len(json_bytes))
                if blob_path is not None:
                    try:
                        blob_path.unlink(missing_ok=True)
                    except OSError:
                        self._track_unreclaimed_file_locked(blob_path, len(blob or b""))
            code = "storage_full" if exc.errno in (errno.ENOSPC, errno.EDQUOT) else "storage_error"
            raise TransportError(f"failed to persist upload queue item: {exc}",
                                 operation="upload_queue.enqueue", code=code, retryable=True) from exc

    def _reclaim_retired_locked(self) -> None:
        self._retry_unreclaimed_blobs_locked()
        for rec in [r for r in self._records.values() if r.retired]:
            self._delete_record_locked(rec, sync=False)

    def enqueue(
        self,
        payload: dict[str, Any],
        *,
        attachment: Optional[bytes | bytearray | memoryview] = None,
        attachment_name: Optional[str] = None,
        attachment_content_type: Optional[str] = None,
        priority: int = 0,
    ) -> Optional[str]:
        """Atomically persist one item; returns ``item_id`` or ``None`` if dropped."""
        payload_snapshot, blob = self._validate_enqueue_inputs(
            payload, attachment, attachment_name, attachment_content_type, priority
        )
        blob_sha = _sha256_hex(blob) if blob is not None else None
        blob_size = len(blob) if blob is not None else 0

        with self._lock:
            self._reclaim_retired_locked()
            item_id = str(uuid.uuid4())
            seq = self._sequence + 1
            stem = self._stem(seq, item_id)
            blob_name = f"{stem}.blob" if blob is not None else None
            created_at = float(self._wall_clock())
            meta = {
                "item_id": item_id, "sequence": seq, "priority": priority,
                "created_at": created_at, "payload": payload_snapshot,
                "attachment_file": blob_name,
                "attachment_name": attachment_name if blob is not None else None,
                "attachment_content_type": attachment_content_type if blob is not None else None,
                "attachment_size": blob_size, "attachment_sha256": blob_sha,
            }
            json_bytes = _canonical_json_bytes({
                "version": _SCHEMA_VERSION,
                "sha256": _sha256_hex(_canonical_json_bytes(meta)),
                "meta": meta,
            })
            item_total_bytes = len(json_bytes) + blob_size
            if item_total_bytes > self.max_bytes:
                raise InputValidationError(
                    f"item size {item_total_bytes} exceeds queue max_bytes ({self.max_bytes})",
                    operation="upload_queue.enqueue",
                )

            if self._unreclaimed_unknown_paths:
                self._dropped_quota += 1
                return None

            # Do not admit new items while retired cleanup failures keep quota saturated.
            if any(r.retired for r in self._records.values()):
                if len(self._records) >= self.max_items or self._occupied_bytes_locked() + item_total_bytes > self.max_bytes:
                    self._dropped_quota += 1
                    return None

            victims = self._select_eviction_victims_locked(
                incoming_priority=priority, incoming_bytes=item_total_bytes
            )
            if victims is None:
                self._dropped_quota += 1
                return None

            blob_path = (self.path / blob_name) if blob_name is not None else None
            json_path = self.path / f"{stem}.json"
            self._persist_files(json_path, json_bytes, blob_path, blob)

            self._sequence = seq
            self._records[item_id] = _RecordIndex(
                item_id=item_id, sequence=seq, priority=priority, created_at=created_at,
                json_path=json_path, blob_path=blob_path, json_bytes=len(json_bytes),
                attachment_bytes=blob_size, attachment_sha256=blob_sha,
            )
            self._bytes += item_total_bytes
            self._enqueued += 1

            evicted_any = False
            for victim in victims:
                self._evicted += 1
                if self._delete_record_locked(victim, sync=False):
                    evicted_any = True
                else:
                    # Mark unremovable victim retired so it is never delivered and blocks
                    # unbounded growth until storage cleanup succeeds.
                    victim.retired = True
                    victim.next_retry_at = self._clock() + self._compute_backoff(1)
            if evicted_any:
                try:
                    _fsync_dir(self.path)
                except OSError as exc:
                    log.warning("post-eviction dir fsync failed (new item already durable): %s", exc)
            self._cond.notify_all()
            return item_id

    def _select_eviction_victims_locked(
        self, *, incoming_priority: int, incoming_bytes: int
    ) -> Optional[list[_RecordIndex]]:
        need_items = max(0, len(self._records) + 1 - self.max_items)
        need_bytes = max(0, self._occupied_bytes_locked() + incoming_bytes - self.max_bytes)
        if need_items == 0 and need_bytes == 0:
            return []
        candidates = sorted(
            (
                r for r in self._records.values()
                if not r.retired and r.item_id != self._in_flight_id and r.priority <= incoming_priority
            ),
            key=lambda r: (r.priority, r.sequence),
        )
        chosen: list[_RecordIndex] = []
        freed_bytes = 0
        for rec in candidates:
            chosen.append(rec)
            freed_bytes += rec.total_bytes
            if len(chosen) >= need_items and freed_bytes >= need_bytes:
                return chosen
        return None

    # -- Delivery & worker --------------------------------------------------- #
    def _next_eligible_record_locked(self, now: float, *, respect_backoff: bool) -> Optional[_RecordIndex]:
        eligible = [
            r for r in self._records.values()
            if (not respect_backoff) or r.next_retry_at <= now
        ]
        if not eligible:
            return None
        # Retired records ready for cleanup run first (no network call) to reclaim quota.
        retired = [r for r in eligible if r.retired]
        if retired:
            return min(retired, key=lambda r: r.sequence)
        return min(eligible, key=lambda r: (-r.priority, r.sequence))

    def _record_delivery_failure_locked(self, item_id: str, exc: BaseException) -> float:
        rec = self._records.get(item_id)
        attempts = 1
        if rec is not None:
            rec.attempts += 1
            attempts = rec.attempts
        self._failed_attempts += 1
        self._consecutive_failures += 1
        self._last_error = f"{type(exc).__name__}: {str(exc)[:160]}"
        delay = self._compute_backoff(attempts)
        if rec is not None:
            rec.next_retry_at = self._clock() + delay
        self._cond.notify_all()
        return delay

    def process_one(
        self,
        sender: Optional[Callable[[UploadItem], Any]] = None,
        *,
        respect_backoff: bool = True,
    ) -> bool:
        """Attempt to deliver (or finish retiring) the highest-priority eligible item once."""
        fn = sender if sender is not None else self._sender
        if fn is None:
            raise ConfigurationError("no sender callback configured for ReliableUploadQueue",
                                     operation="upload_queue.deliver")
        while True:
            with self._lock:
                self._retry_unreclaimed_blobs_locked()
                if self._in_flight_id is not None:
                    return False
                now = self._clock()
                record = self._next_eligible_record_locked(now, respect_backoff=respect_backoff)
                if record is None:
                    return False
                if record.retired:
                    if self._delete_record_locked(record, sync=True):
                        continue
                    record.attempts += 1
                    record.next_retry_at = self._clock() + self._compute_backoff(record.attempts)
                    return False
                try:
                    _idx, meta, blob = self._parse_and_verify_json(record.json_path, verify_blob=True)
                except _CorruptRecordError as exc:
                    removed_json = self._quarantine_file(record.json_path, f"read-time corrupt: {exc}")
                    if record.blob_path is not None and record.blob_path.exists():
                        if not self._quarantine_file(record.blob_path, "paired with corrupt json"):
                            self._track_unreclaimed_file_locked(record.blob_path, record.attachment_bytes)
                    if removed_json:
                        self._records.pop(record.item_id, None)
                        self._bytes = max(0, self._bytes - record.total_bytes)
                        try:
                            _fsync_dir(self.path)
                        except OSError:
                            pass
                        continue
                    self._record_delivery_failure_locked(record.item_id, exc)
                    return False
                except OSError as exc:
                    delay = self._record_delivery_failure_locked(record.item_id, exc)
                    log.warning("transient storage read error for item=%s (retry in %.2fs): %s",
                                record.item_id, delay, exc)
                    return False

                item = UploadItem(
                    item_id=record.item_id, sequence=record.sequence, priority=record.priority,
                    created_at=record.created_at, payload=meta["payload"], attachment=blob,
                    attachment_name=meta.get("attachment_name"),
                    attachment_content_type=meta.get("attachment_content_type"),
                    attachment_sha256=meta.get("attachment_sha256"), attempts=record.attempts + 1,
                )
                self._in_flight_id = record.item_id
                break

        try:
            fn(item)
        except Exception as exc:
            with self._lock:
                self._in_flight_id = None
                delay = self._record_delivery_failure_locked(item.item_id, exc)
            log.warning("upload delivery failed item=%s attempts=%d next_retry_sec=%.2f err=%s",
                        item.item_id, item.attempts, delay, self._last_error)
            return False

        with self._lock:
            self._in_flight_id = None
            self._delivered += 1
            self._consecutive_failures = 0
            self._last_error = ""
            rec = self._records.get(item.item_id)
            if rec is not None:
                # Mark retired IMMEDIATELY so a metadata unlink failure never re-invokes sender.
                rec.retired = True
                if not self._delete_record_locked(rec, sync=True):
                    rec.attempts += 1
                    rec.next_retry_at = self._clock() + self._compute_backoff(rec.attempts)
            self._cond.notify_all()
        return True

    def _compute_backoff(self, attempts: int) -> float:
        raw = min(self.max_backoff_sec, self.base_backoff_sec * (2 ** min(max(0, attempts - 1), 30)))
        if self.jitter_ratio <= 0.0:
            return raw
        factor = 1.0 + self.jitter_ratio * (2.0 * self._rng.random() - 1.0)
        return max(0.0, min(self.max_backoff_sec, raw * factor))

    def start(self, sender: Optional[Callable[[UploadItem], Any]] = None) -> None:
        with self._lock:
            if sender is not None:
                self._sender = sender
            if self._sender is None:
                raise ConfigurationError("sender callback must be supplied before start()",
                                         operation="upload_queue.start")
            if self._worker is not None and self._worker.is_alive():
                return
            self._stop_event.clear()
            self._worker = threading.Thread(
                target=self._worker_loop, name="recamera-reliable-upload", daemon=True
            )
            self._worker.start()

    def flush_now(self) -> None:
        with self._lock:
            for rec in self._records.values():
                rec.next_retry_at = 0.0
            self._cond.notify_all()

    def stop(self, timeout: float = 5.0) -> bool:
        with self._lock:
            self._stop_event.set()
            worker = self._worker
            self._cond.notify_all()
        if worker is None:
            return True
        if threading.current_thread() is not worker:
            worker.join(timeout=timeout)
        stopped = not worker.is_alive()
        if stopped:
            with self._lock:
                if self._worker is worker:
                    self._worker = None
        return stopped

    def _worker_loop(self) -> None:
        while not self._stop_event.is_set():
            with self._lock:
                if self._stop_event.is_set():
                    return
                if self._in_flight_id is not None or not self._records:
                    self._cond.wait(timeout=self.poll_interval_sec)
                    continue
                now = self._clock()
                earliest_due = min(r.next_retry_at for r in self._records.values())
                if now < earliest_due:
                    wait_sec = min(earliest_due - now, self.poll_interval_sec)
                    self._cond.wait(timeout=max(0.005, wait_sec))
                    continue
            try:
                self.process_one(respect_backoff=True)
            except Exception as exc:
                log.exception("unexpected upload worker error: %s", exc)
                with self._lock:
                    self._last_error = f"{type(exc).__name__}: {str(exc)[:160]}"
                    self._cond.wait(timeout=self.poll_interval_sec)

    @property
    def pending_count(self) -> int:
        with self._lock:
            return sum(1 for r in self._records.values() if not r.retired)

    @property
    def pending_bytes(self) -> int:
        with self._lock:
            return sum(r.total_bytes for r in self._records.values() if not r.retired)

    def stats(self) -> dict[str, Any]:
        with self._lock:
            cleanup_pending = sum(1 for r in self._records.values() if r.retired)
            return {
                "pending_count": sum(1 for r in self._records.values() if not r.retired),
                "pending_bytes": sum(r.total_bytes for r in self._records.values() if not r.retired),
                "occupied_bytes": self._occupied_bytes_locked(),
                "unreclaimed_bytes": self._unreclaimed_bytes_locked(),
                "cleanup_pending": cleanup_pending,
                "quarantine_bytes": self._quarantine_dir_bytes(),
                "max_items": self.max_items,
                "max_bytes": self.max_bytes,
                "max_quarantine_bytes": self.max_quarantine_bytes,
                "max_quarantine_items": self.max_quarantine_items,
                "enqueued": self._enqueued,
                "delivered": self._delivered,
                "evicted": self._evicted,
                "dropped_quota": self._dropped_quota,
                "failed_attempts": self._failed_attempts,
                "corrupt_quarantined": self._corrupt_quarantined,
                "consecutive_failures": self._consecutive_failures,
                "running": self._worker is not None and self._worker.is_alive(),
                "last_error": self._last_error,
            }

    def __enter__(self) -> "ReliableUploadQueue":
        if self._sender is not None:
            self.start()
        return self

    def __exit__(self, *exc) -> None:
        self.stop()


__all__ = [
    "DEFAULT_MAX_ATTACHMENT_BYTES",
    "DEFAULT_MAX_BYTES",
    "DEFAULT_MAX_ITEMS",
    "DEFAULT_MAX_QUARANTINE_BYTES",
    "DEFAULT_MAX_QUARANTINE_ITEMS",
    "ReliableUploadQueue",
    "UploadItem",
    "default_upload_queue_dir",
]
