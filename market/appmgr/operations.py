"""Durable asynchronous operations and the lightweight App Center event bus.

The HTTP request thread only validates an action and enqueues it.  A single
worker executes mutations in order; this matches appmgr's existing process-wide
busy gate while keeping uploads/install/restart from holding an nginx request
open.  Operation history is diagnostic state under ``APPMGR_DIR``.  Queued or
running records found after a daemon restart are marked failed because Python
callables cannot be reconstructed safely from a journal. The install transaction
reconciler may subsequently replace that outcome using its verified result and
exact operation/upload/target binding; it never replays the callback.
"""
from __future__ import annotations

import copy
import errno
import json
import os
import queue
import re
import tempfile
import threading
import time
import uuid
from typing import Callable, Optional

from . import paths
from .installer import FirmwareInstallError


TERMINAL = frozenset(("succeeded", "completed", "failed"))
ACTIVE = frozenset(("queued", "running"))
MAX_HISTORY = 200
_UPLOAD_ID = re.compile(r"[0-9a-f]{32}\Z")
_REQUEST_FINGERPRINT = re.compile(r"[0-9a-f]{64}\Z")
_UNSUPPORTED_DIR_FSYNC = frozenset(filter(None, (
    errno.EINVAL,
    getattr(errno, "ENOTSUP", None),
    getattr(errno, "EOPNOTSUPP", None),
)))


def _fsync_dir(path: str) -> None:
    """Durably publish a replaced journal directory entry when supported."""
    try:
        fd = os.open(path, os.O_RDONLY)
    except OSError as exc:
        if exc.errno in _UNSUPPORTED_DIR_FSYNC:
            return
        raise
    try:
        os.fsync(fd)
    except OSError as exc:
        if exc.errno not in _UNSUPPORTED_DIR_FSYNC:
            raise
    finally:
        os.close(fd)


class OperationBusyError(RuntimeError):
    """The bounded mutation queue cannot safely accept another callback."""


class EventCapacityError(RuntimeError):
    """The bounded SSE fan-out already has its maximum live subscribers."""


class EventBus:
    """Bounded fan-out used by ``GET /api/app-center/v1/events`` SSE clients."""

    def __init__(self, subscriber_depth: int = 64,
                 max_subscribers: Optional[int] = None):
        self._lock = threading.Lock()
        self._subscribers: set[queue.Queue] = set()
        self._subscriber_depth = max(4, int(subscriber_depth))
        self._max_subscribers = max(
            1, int(paths.MAX_SSE_SUBSCRIBERS if max_subscribers is None
                   else max_subscribers))
        self._sequence = 0

    def publish(self, kind: str, **payload) -> dict:
        with self._lock:
            self._sequence += 1
            event = {
                "id": self._sequence,
                "type": str(kind),
                "ts": time.time(),
                **payload,
            }
            subscribers = list(self._subscribers)
        for target in subscribers:
            try:
                target.put_nowait(event)
            except queue.Full:
                # Events only invalidate the front-end cache; retain the newest
                # signal instead of allowing a slow browser to grow memory.
                try:
                    target.get_nowait()
                except queue.Empty:
                    pass
                try:
                    target.put_nowait(event)
                except queue.Full:
                    pass
        return event

    def subscribe(self) -> queue.Queue:
        target: queue.Queue = queue.Queue(maxsize=self._subscriber_depth)
        with self._lock:
            if len(self._subscribers) >= self._max_subscribers:
                raise EventCapacityError(
                    "App Center event stream connection limit reached")
            self._subscribers.add(target)
        return target

    def unsubscribe(self, target: queue.Queue) -> None:
        with self._lock:
            self._subscribers.discard(target)


class OperationManager:
    """One-worker durable operation registry."""

    def __init__(self, journal: Optional[str] = None,
                 event_bus: Optional[EventBus] = None,
                 queue_depth: Optional[int] = None,
                 on_terminal: Optional[Callable[[dict], None]] = None):
        self.journal = journal or paths.operation_state_file()
        self.events = event_bus or EventBus()
        self.on_terminal = on_terminal
        self._lock = threading.RLock()
        self._max_pending = max(
            1, int(paths.MAX_PENDING_OPERATIONS if queue_depth is None
                   else queue_depth))
        # Reserve one internal slot for the close sentinel. Public submission
        # is still capped at _max_pending below.
        self._queue: queue.Queue = queue.Queue(maxsize=self._max_pending + 1)
        self._worker: Optional[threading.Thread] = None
        self._closed = False
        self._records = self._load()
        interrupted = False
        now = time.time()
        for record in self._records:
            if record.get("status") in ACTIVE:
                record.update({
                    "status": "failed",
                    "finished_at": now,
                    "updated_at": now,
                    "error": "appmgr restarted before the operation completed",
                    "message": "interrupted by appmgr restart",
                    "interrupted_by_restart": True,
                    "progress": {"percent": 100},
                })
                interrupted = True
        if interrupted:
            self._save()

    def _load(self) -> list[dict]:
        try:
            with open(self.journal) as source:
                value = json.load(source)
        except (FileNotFoundError, OSError, ValueError):
            return []
        records = value.get("operations") if isinstance(value, dict) else None
        if not isinstance(records, list):
            return []
        return [dict(item) for item in records if isinstance(item, dict)][-MAX_HISTORY:]

    def _save(self) -> None:
        directory = os.path.dirname(self.journal)
        directory_existed = os.path.lexists(directory)
        os.makedirs(directory, mode=0o700, exist_ok=True)
        if not directory_existed:
            _fsync_dir(os.path.dirname(directory) or ".")
        fd, temporary = tempfile.mkstemp(prefix=".operations.", dir=directory)
        try:
            payload = {"schema_version": 1, "operations": self._records[-MAX_HISTORY:]}
            with os.fdopen(fd, "w") as output:
                json.dump(payload, output, indent=2, sort_keys=True)
                output.flush()
                os.fsync(output.fileno())
            os.replace(temporary, self.journal)
            temporary = None
            _fsync_dir(directory)
        finally:
            if temporary:
                try:
                    os.unlink(temporary)
                except OSError:
                    pass

    def _ensure_worker(self) -> None:
        if self._worker is not None and self._worker.is_alive():
            return
        if self._closed:
            raise RuntimeError("operation manager is closed")
        self._worker = threading.Thread(
            target=self._run, daemon=True, name="appmgr-operations")
        self._worker.start()

    def submit(self, kind: str, app_id: Optional[str],
               callback: Callable[[], object], *,
               upload_id: Optional[str] = None,
               request_fingerprint: Optional[str] = None,
               install_target: Optional[dict] = None) -> dict:
        if upload_id is not None and (
                not isinstance(upload_id, str)
                or _UPLOAD_ID.fullmatch(upload_id) is None):
            raise ValueError("invalid upload_id")
        if request_fingerprint is not None and (
                not isinstance(request_fingerprint, str)
                or _REQUEST_FINGERPRINT.fullmatch(request_fingerprint) is None):
            raise ValueError("invalid request_fingerprint")
        if request_fingerprint is not None and upload_id is None:
            raise ValueError("request_fingerprint requires upload_id")
        now = time.time()
        record = {
            "id": uuid.uuid4().hex,
            "type": str(kind),
            "app_id": app_id,
            "status": "queued",
            "progress": {"percent": 0},
            "message": "queued",
            "error": None,
            "created_at": now,
            "updated_at": now,
        }
        if upload_id is not None:
            record["upload_id"] = upload_id
        if request_fingerprint is not None:
            record["request_fingerprint"] = request_fingerprint
        if install_target is not None:
            if kind != "install" or upload_id is None or request_fingerprint is None:
                raise ValueError("install_target requires a correlated install operation")
            record["install_target"] = dict(install_target)
            self.install_binding(record)
        with self._lock:
            if self._closed:
                raise OperationBusyError("operation manager is closed")
            if upload_id is not None:
                existing = next((
                    item for item in reversed(self._records)
                    if item.get("upload_id") == upload_id
                ), None)
                if existing is not None:
                    if (existing.get("type") != str(kind)
                            or existing.get("app_id") != app_id):
                        raise OperationBusyError(
                            "upload_id is already bound to a different operation")
                    if (existing.get("request_fingerprint")
                            != request_fingerprint or
                            existing.get("install_target") != install_target):
                        raise OperationBusyError(
                            "upload_id finalize request does not match the "
                            "original operation")
                    # The upload is a single-use idempotency key.  In particular,
                    # a client that lost the original HTTP 202 response must get
                    # the exact already-persisted operation instead of scheduling
                    # the same root-code install a second time.
                    return dict(existing)
            if app_id is not None:
                active = next((item for item in reversed(self._records)
                               if item.get("app_id") == app_id
                               and item.get("status") in ACTIVE), None)
                if active is not None:
                    raise OperationBusyError(
                        "operation %s is already active for app %s" %
                        (active.get("id"), app_id))
            if self._queue.qsize() >= self._max_pending:
                raise OperationBusyError(
                    "operation queue capacity reached; retry after an active operation finishes")
            self._records.append(record)
            self._records = self._records[-MAX_HISTORY:]
            try:
                self._save()
                self._ensure_worker()
                self._queue.put_nowait((record["id"], callback))
            except Exception as exc:
                # No callback was accepted. Keep a terminal in-memory binding
                # (and persist it best-effort) so an uncertain journal fsync or
                # queue-start failure can never turn the same upload_id into a
                # second install attempt in this daemon.
                record.update({
                    "status": "failed",
                    "finished_at": time.time(),
                    "updated_at": time.time(),
                    "error": "%s: %s" % (type(exc).__name__, exc),
                    "message": "operation was not accepted",
                    "progress": {"percent": 100},
                })
                try:
                    self._save()
                except Exception:
                    pass
                raise
        try:
            self.events.publish("operation", operation=dict(record))
        except Exception:
            # The durable queue admission already succeeded. Observer fan-out
            # is advisory and must never make the caller believe it did not.
            pass
        return dict(record)

    def _update(self, operation_id: str, **fields) -> Optional[dict]:
        with self._lock:
            found = None
            for record in self._records:
                if record.get("id") == operation_id:
                    record.update(fields)
                    record["updated_at"] = time.time()
                    found = dict(record)
                    break
            if found is not None:
                self._save()
        if found is not None:
            self.events.publish("operation", operation=found)
        return found

    def _run(self) -> None:
        while True:
            item = self._queue.get()
            if item is None:
                return
            operation_id, callback = item
            try:
                self._update(operation_id, status="running",
                             message="running", started_at=time.time(),
                             progress={"percent": 10})
            except Exception:
                # _update mutates the in-memory record before journal replace.
                # A transient persistence error must not kill the sole worker
                # before the callback gets its cleanup/finalization chance.
                pass
            try:
                result = callback()
            except BaseException as exc:
                # Do not leak a traceback or arbitrary repr through the public
                # API.  The concrete exception class plus message is actionable
                # and is also recorded in appmgr's normal audit/log paths.
                message = "%s: %s" % (type(exc).__name__, exc)
                failure = {}
                if isinstance(exc, FirmwareInstallError):
                    failure["error_detail"] = {"code": exc.code, **exc.details}
                try:
                    self._update(operation_id, status="failed", error=message,
                                 message="failed", finished_at=time.time(),
                                 progress={"percent": 100}, **failure)
                except Exception:
                    pass
            else:
                try:
                    # A queued launch can finish admission while the app is
                    # still waiting for a model or a resource. Release the
                    # operation so it can be stopped, without claiming READY.
                    waiting = (isinstance(result, dict) and result.get("pending") is True
                               and result.get("started") is False and
                               result.get("observed_state") in ("waiting_resource", "waiting_dependency"))
                    self._update(operation_id, status="completed" if waiting else "succeeded", error=None,
                                 result=result, message=result["observed_state"] if waiting else "completed",
                                 finished_at=time.time(),
                                 progress={"percent": 100})
                except Exception:
                    pass
            if self.on_terminal is not None:
                try:
                    record = next(item for item in self.list() if item["id"] == operation_id)
                    self.on_terminal(record)
                except Exception:
                    # The install journal remains the recovery authority if
                    # persisting its result/acknowledgement fails.
                    pass

    @staticmethod
    def install_binding(record: dict) -> dict:
        fields = ("id", "type", "app_id", "upload_id", "request_fingerprint", "install_target")
        if (not isinstance(record, dict) or record.get("type") != "install" or
                any(record.get(field) is None for field in fields)):
            raise ValueError("install operation has no durable correlation")
        target = record["install_target"]
        if (not all(isinstance(record[field], str) for field in fields[:-1]) or
                not paths.valid_app_id(record["app_id"]) or
                _UPLOAD_ID.fullmatch(record["id"]) is None or
                _UPLOAD_ID.fullmatch(record["upload_id"]) is None or
                _REQUEST_FINGERPRINT.fullmatch(record["request_fingerprint"]) is None or
                not isinstance(target, dict) or
                not isinstance(target.get("version"), str) or
                not isinstance(target.get("release_id"), str) or
                not isinstance(target.get("package_sha256"), str) or
                _REQUEST_FINGERPRINT.fullmatch(target["package_sha256"]) is None):
            raise ValueError("invalid install operation identity")
        return {field: copy.deepcopy(record[field]) for field in fields}

    def reconcile_install(self, transaction: dict, *, committed: bool) -> dict:
        """Use only an exact transaction binding to repair an install result.

        The caller verifies the published payload or completes rollback first.
        A transaction is authoritative even if a post-commit callback failed.
        """
        binding = transaction.get("operation_binding")
        if self.install_binding(binding) != binding:
            raise ValueError("invalid install operation binding")
        target = binding["install_target"]
        if (binding["app_id"] != transaction.get("app_id") or
                target.get("version") != transaction.get("target_version") or
                target.get("release_id") != transaction.get("target_release_id")):
            raise ValueError("install transaction target does not match operation")
        with self._lock:
            record = next((item for item in self._records if item.get("id") == binding["id"]), None)
            if record is None or self.install_binding(record) != binding:
                raise ValueError("install transaction operation identity mismatch")
            result = transaction.get("result") if committed else None
            if committed and (not isinstance(result, dict) or
                              result.get("id") != binding["app_id"] or
                              result.get("version") != target["version"] or
                              result.get("installed") is not True):
                raise ValueError("committed install transaction has invalid result")
            previous = dict(record)
            record.pop("error_detail", None)
            record.update(
                status="succeeded" if committed else "failed", result=result,
                error=None if committed else transaction.get("recovery_error", "Installation interrupted; rolled back"),
                message="completed" if committed else "interrupted installation rolled back",
                interrupted_by_restart=False, progress={"percent": 100},
                updated_at=time.time(), finished_at=record.get("finished_at") or time.time())
            try:
                self._save()
            except Exception:
                record.clear()
                record.update(previous)
                raise
            result_record = dict(record)
        try:
            self.events.publish("operation", operation=result_record)
        except Exception:
            pass
        return result_record

    def list(self) -> list[dict]:
        with self._lock:
            return [dict(item) for item in reversed(self._records)]

    def active_for(self, app_id: str) -> Optional[dict]:
        with self._lock:
            for item in reversed(self._records):
                if item.get("app_id") == app_id and item.get("status") in ACTIVE:
                    return dict(item)
        return None

    def has_pending(self) -> bool:
        """Whether an accepted user mutation is queued or executing."""
        with self._lock:
            return any(item.get("status") in ACTIVE for item in self._records)

    def for_upload(self, upload_id: str) -> Optional[dict]:
        """Return the operation durably correlated with one upload, if any."""
        if not isinstance(upload_id, str) or _UPLOAD_ID.fullmatch(upload_id) is None:
            return None
        with self._lock:
            for item in reversed(self._records):
                if item.get("upload_id") == upload_id:
                    return dict(item)
        return None

    def close(self) -> None:
        with self._lock:
            if self._closed:
                return
            self._closed = True
            worker = self._worker
            if worker is not None:
                self._queue.put_nowait(None)
        if worker is not None and worker is not threading.current_thread():
            worker.join(timeout=2.0)
