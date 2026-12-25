"""Local multi-model RKNN service for reCamera application processes."""

from __future__ import annotations

import argparse
from contextlib import contextmanager, nullcontext
import hashlib
import json
import logging
import os
import re
import signal
import socket
import stat
import struct
import threading
import time
import uuid
from dataclasses import dataclass, field
from typing import Any, Mapping, Optional, Protocol, Sequence

import numpy as np

from kit.runtime._inference_protocol import ProtocolError, recv_message, send_message
from kit.runtime._inference_protocol import MAX_MESSAGE_BYTES, MAX_TENSORS
from kit.runtime._inference_shared import SHARED_IO_VERSION, send_fds
from kit.runtime import ctypes_rknn as _ctypes_rknn
from kit.runtime.ctypes_rknn import CtypesUnsupportedModel, _BoundIOUnavailable
from kit.runtime.engine import (
    ModelSpec,
    TensorSpec,
    _default_runtime_factory,
    _runtime_for_spec,
)

from .driver_lock import NpuDriverCoordinator
from ._concurrency import NativeOperationGate
from ._memory import DeferredCycleCollector, service_runtime
from .authorization import (
    AuthorizationError,
    AuthorizationPending,
    ClientAuthorization,
    ModelAuthorization,
    RegistryAuthorizer,
)
from .scheduler import (
    MAX_CONCURRENT_MODELS,
    DeadlineExceededError,
    FairScheduler,
    QueueFullError,
    ScheduledJob,
)


DEFAULT_SOCKET = "/run/recamera/inferenced.sock"
DEFAULT_ALLOWED_ROOTS = (
    "/userdata/local/apps",
    "/userdata/local/artifacts",
    "/userdata/local/models",
    "/oem/usr/share/model",
)
log = logging.getLogger(__name__)
_IDENTIFIER = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,63}\Z")


class Backend(Protocol):
    def load(self, path: str, spec: Mapping[str, Any]) -> Any: ...
    def infer(self, handle: Any, inputs: Sequence[np.ndarray]) -> list[np.ndarray]: ...
    def release(self, handle: Any) -> None: ...


class RknnBackend:
    """Real target backend.  Every context lives in this daemon process.

    Independent contexts may infer concurrently under shared kernel fences.
    Load/release use an exclusive fence, also honored by existing rkipc builds.
    The service separately protects each context, its DMA bindings and lifetime.
    """

    def __init__(self, *, runtime_factory=None, coordinator=None) -> None:
        self._runtime_factory = runtime_factory
        self.coordinator = coordinator or NpuDriverCoordinator()
        self._native_gate = NativeOperationGate()
        self._cycles = DeferredCycleCollector()
        self._cleanup_local = threading.local()

    def _new_runtime(self, model_spec: Optional[ModelSpec] = None):
        if self._runtime_factory is not None:
            return self._runtime_factory()
        if model_spec is None:
            # Keep the small internal hook source-compatible for diagnostics
            # and vendor tests that instantiate a backend directly.
            return service_runtime(_default_runtime_factory())
        return service_runtime(_runtime_for_spec(model_spec))

    @staticmethod
    def _needs_collection(handle):
        return (getattr(handle, "backend", None) != "ctypes"
                and getattr(handle, "collects_output_cycles", False) is not True)

    def _defer_collection(self):
        self._cycles.request()
        self._cleanup_local.pending = True

    def output_cleanup(self, handle):
        if self._needs_collection(handle):
            # Called on the connection thread before queuing inference. Its
            # response may finish before a timed-out worker finishes executing.
            self._cleanup_local.pending = True
            return self.response_finished
        return None

    def response_finished(self):
        if getattr(self._cleanup_local, "pending", False):
            self._cleanup_local.pending = False
            self._cycles.request()

    def collect_pending(self, *, force=False, wait=False):
        # The accept loop must not wait behind a running model. No extra NPU
        # flock is acquired for GC, and ctypes-only workloads never request it.
        # Workers wait once GC is due: repeated nonblocking attempts could
        # starve cleanup forever while unrelated contexts remain busy.
        if not self._cycles.pending(force=force):
            return False
        with self._native_gate.exclusive(blocking=force or wait) as acquired:
            if not acquired:
                return False
            return self._cycles.collect(force=force)

    def _inference_driver(self):
        # Explicit custom coordinators retain their original hold() contract.
        return getattr(self.coordinator, "inference", self.coordinator.hold)()

    @contextmanager
    def admission(self, validate):
        # A worker can wait for GC or an older process's exclusive driver lock.
        # Revalidate at the actual native boundary, not just when dequeuing.
        self._cleanup_local.validate = validate
        try:
            yield
        finally:
            del self._cleanup_local.validate

    def _validate_admission(self):
        validate = getattr(self._cleanup_local, "validate", None)
        if validate is not None:
            validate()

    def _select_runtime(self, model_spec: ModelSpec):
        """Return ``(runtime, may_fall_back_to_rknnlite)``.

        A model whose manifest declares no input contract uses the ctypes
        runtime, which reads the contract from the verified graph at init.
        Its IO stays on the general API (no bound/shared IO), as with
        RKNNLite.  Graphs ctypes cannot run fall back to RKNNLite at load,
        including 4D image graphs: without a declared uint8 contract their
        callers may send float pixels, which ctypes rejects for images.
        ``ESK_RKNN_BACKEND=rknnlite|ctypes`` keeps its forcing meaning.
        """
        if self._runtime_factory is not None or model_spec.inputs:
            return self._new_runtime(model_spec), False
        choice = str(os.environ.get("ESK_RKNN_BACKEND", "auto")).strip().lower()
        if choice == "auto" and _ctypes_rknn.library_path():
            return _ctypes_rknn.CtypesRknnModel(
                io_mode="legacy", image_inputs=False), True
        return self._new_runtime(model_spec), False

    @staticmethod
    def backend_name(handle: Any) -> str:
        return "ctypes" if getattr(handle, "backend", None) == "ctypes" else "rknnlite"

    @staticmethod
    def _tensor(raw: Mapping[str, Any]) -> TensorSpec:
        return TensorSpec(
            name=raw.get("name", "tensor"),
            shape=tuple(raw.get("shape") or ()),
            dtype=raw.get("dtype", "uint8"),
            layout=raw.get("layout", "NHWC"),
        )

    def load(self, path: str, spec: Mapping[str, Any]) -> Any:
        model_spec = ModelSpec(
            path=path,
            name=spec.get("name"),
            core_mask=spec.get("core_mask"),
            inputs=tuple(self._tensor(item) for item in spec.get("inputs") or ()),
            outputs=tuple(self._tensor(item) for item in spec.get("outputs") or ()),
        )
        # Backend selection happens before entering the driver lock and before
        # either implementation performs native model loading.
        runtime, may_fall_back = self._select_runtime(model_spec)
        with self._native_gate.exclusive():
            try:
                with self.coordinator.hold() as token:
                    try:
                        self._initialize(token, runtime, path, model_spec)
                    except CtypesUnsupportedModel as unsupported:
                        # Fall back only after safe native context teardown.
                        if not (may_fall_back and getattr(runtime, "released", False)
                                and not getattr(runtime, "native_cleanup_failed", False)):
                            raise
                        log.info("ctypes backend cannot run %s (%s); using RKNNLite",
                                 model_spec.name or path, unsupported)
                        runtime = service_runtime(_default_runtime_factory())
                        self._initialize(token, runtime, path, model_spec)
            finally:
                if self._needs_collection(runtime):
                    self._defer_collection()
                    self.collect_pending(force=True)
        return runtime

    @staticmethod
    def _initialize(token, runtime, path: str, model_spec: ModelSpec) -> None:
        try:
            result = runtime.load_rknn(path)
            if result != 0:
                raise RuntimeError(f"load_rknn failed with status {result!r}")
            if model_spec.core_mask is None:
                result = runtime.init_runtime()
            else:
                result = runtime.init_runtime(core_mask=model_spec.core_mask)
            if result != 0:
                raise RuntimeError(f"init_runtime failed with status {result!r}")
        except BaseException as load_error:
            if getattr(runtime, "native_cleanup_failed", False):
                token.retain_fail_closed(f"model initialization cleanup failed: {load_error}")
                raise
            try:
                released = runtime.release()
                if released not in (None, 0):
                    raise RuntimeError(
                        f"RKNNLite.release returned {released!r} during rollback"
                    )
            except BaseException as release_error:
                token.retain_fail_closed(
                    f"model-load rollback failed for {path}: {release_error}"
                )
            raise

    def infer(self, handle: Any, inputs: Sequence[np.ndarray]) -> list[np.ndarray]:
        needs_collection = self._needs_collection(handle)
        self.collect_pending(force=needs_collection, wait=True)
        with self._native_gate.shared():
            try:
                with self._inference_driver():
                    self._validate_admission()
                    outputs = handle.inference(inputs=list(inputs))
                    if outputs is None:
                        raise RuntimeError("RKNNLite.inference returned no outputs")
                    return list(outputs)
            finally:
                if needs_collection:
                    self._defer_collection()

    def release(self, handle: Any) -> None:
        with self._native_gate.exclusive():
            try:
                with self.coordinator.hold() as token:
                    try:
                        result = handle.release()
                        if result not in (None, 0):
                            raise RuntimeError(f"RKNNLite.release returned {result!r}")
                    except BaseException as exc:
                        token.retain_fail_closed(f"RKNN context teardown failed: {exc}")
                        raise
            finally:
                if self._needs_collection(handle):
                    self._defer_collection()
                    self.collect_pending(force=True)

    def shared_io_size(self, handle):
        return (int(handle.shared_io_size_bytes)
                if getattr(handle, "io_mode", None) == "bound" else 0)

    def open_shared_io(self, handle):
        with self._native_gate.exclusive(), self.coordinator.hold() as token:
            input_buffer = None
            try:
                input_buffer = handle.allocate_input_buffer()
                outputs = handle.allocate_output_buffers()
            except BaseException as allocation_error:
                if getattr(handle, "native_cleanup_failed", False):
                    token.retain_fail_closed(f"shared IO allocation rollback failed: {allocation_error}")
                    raise
                try:
                    if input_buffer is not None:
                        handle.release_input_buffer(input_buffer)
                except BaseException as exc:
                    token.retain_fail_closed(f"shared IO allocation rollback failed: {exc}")
                    raise
                raise
            return input_buffer, outputs

    def close_shared_io(self, handle, channel):
        with self._native_gate.exclusive(), self.coordinator.hold() as token:
            try:
                handle.release_input_buffer(channel.input)
                handle.release_output_buffers(channel.outputs)
            except BaseException as exc:
                token.retain_fail_closed(f"shared IO teardown failed: {exc}")
                raise

    def infer_shared_io(self, handle, channel):
        started = time.monotonic()
        # Collect before admission: a native reader must not upgrade to a GC
        # writer while other readers are executing. DMA-only work schedules no GC.
        self.collect_pending(wait=True)
        with self._native_gate.shared():
            with self._inference_driver():
                self._validate_admission()
                admitted = time.monotonic()
                handle.infer_dma_buffers(channel.input, channel.outputs)
        return {
            "driver_wait": (admitted - started) * 1000.0,
            "runtime": (time.monotonic() - admitted) * 1000.0,
        }


class FakeBackend:
    """Deterministic host backend used by integration tests."""

    def __init__(self, infer_delay: float = 0.0) -> None:
        self.infer_delay = float(infer_delay)
        self.loaded: list[str] = []
        self.released: list[str] = []
        self.calls: list[str] = []

    def load(self, path: str, spec: Mapping[str, Any]) -> dict[str, Any]:
        # The real service loads from a verified, held descriptor exposed via
        # /proc/self/fd/N.  Resolve it here so host assertions retain the
        # canonical installed path rather than a transient descriptor number.
        canonical = os.path.realpath(path)
        self.loaded.append(canonical)
        return {"path": canonical, "spec": dict(spec)}

    def infer(self, handle: Mapping[str, Any], inputs: Sequence[np.ndarray]) -> list[np.ndarray]:
        if self.infer_delay:
            time.sleep(self.infer_delay)
        self.calls.append(str(handle["path"]))
        return [np.asarray(value) + 1 for value in inputs]

    def release(self, handle: Mapping[str, Any]) -> None:
        self.released.append(str(handle["path"]))

    @staticmethod
    def backend_name(handle: Any) -> str:
        return "fake"


@dataclass
class _Model:
    key: str
    path: str
    sha256: str
    memory_mb: int
    priority: int
    max_fps: float
    spec_key: str
    handle: Any
    inputs: tuple[Mapping[str, Any], ...] = ()
    aliases: set[tuple[str, str]] = field(default_factory=set)
    next_allowed: float = 0.0
    calls: int = 0
    failures: int = 0
    total_ms: float = 0.0
    last_ms: float = 0.0
    operation_lock: Any = field(default_factory=threading.RLock, repr=False)


@dataclass
class _SharedIO:
    input: Any
    outputs: list
    token: str = field(default_factory=lambda: uuid.uuid4().hex)
    sequence: int = 0
    poisoned: bool = False

    @property
    def size(self):
        return sum(int(item.size) + int(item.offset)
                   for item in [self.input, *self.outputs])

    def describe(self):
        def metadata(item):
            result = dict(item.describe())
            result.pop("fd", None)
            return result
        return {"version": SHARED_IO_VERSION, "token": self.token,
                "input": metadata(self.input),
                "outputs": [metadata(item) for item in self.outputs]}


@dataclass
class _Client:
    id: str
    app_id: str
    instance_id: str
    generation: int
    pid: int
    uid: int
    gid: int
    authorization: Optional[ClientAuthorization] = None
    aliases: dict[str, str] = field(default_factory=dict)
    shared_io: dict[str, _SharedIO] = field(default_factory=dict)
    closing: bool = False


def _error(code: str, message: str, *, retryable: bool = False, **details) -> dict:
    return {
        "ok": False,
        "error": {
            "code": code,
            "message": message,
            "retryable": bool(retryable),
            "details": details,
        },
    }


def _inside(path: str, roots: Sequence[str]) -> bool:
    return any(path == root or path.startswith(root.rstrip("/") + os.sep) for root in roots)


def _sha256(path: str) -> str:
    digest = hashlib.sha256()
    with open(path, "rb") as stream:
        for chunk in iter(lambda: stream.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _hash_fd(fd: int) -> tuple[str, int]:
    digest = hashlib.sha256()
    size = 0
    os.lseek(fd, 0, os.SEEK_SET)
    while True:
        chunk = os.read(fd, 1024 * 1024)
        if not chunk:
            break
        digest.update(chunk)
        size += len(chunk)
    os.lseek(fd, 0, os.SEEK_SET)
    return digest.hexdigest(), size


def _open_verified_model(policy: ModelAuthorization) -> tuple[int, str]:
    """Bind load_rknn to the exact appmgr-authorized model inode and bytes."""

    flags = os.O_RDONLY | getattr(os, "O_CLOEXEC", 0)
    flags |= getattr(os, "O_NOFOLLOW", 0)
    try:
        fd = os.open(policy.path, flags)
    except OSError as exc:
        raise AuthorizationError(
            f"cannot open authorized model {policy.artifact_id}: {exc}"
        ) from exc
    try:
        before = os.fstat(fd)
        if not stat.S_ISREG(before.st_mode):
            raise AuthorizationError("authorized model is no longer a regular file")
        if before.st_size != policy.size:
            raise AuthorizationError("authorized model size changed after app admission")
        digest, size = _hash_fd(fd)
        after = os.fstat(fd)
        if (
            size != policy.size
            or digest != policy.sha256
            or before.st_dev != after.st_dev
            or before.st_ino != after.st_ino
            or before.st_size != after.st_size
            or before.st_mtime_ns != after.st_mtime_ns
            or before.st_ctime_ns != after.st_ctime_ns
        ):
            raise AuthorizationError(
                "authorized model bytes changed after app admission"
            )
        return fd, digest
    except BaseException:
        os.close(fd)
        raise


class InferenceService:
    """Own managed RKNN contexts and serve multiple application clients."""

    def __init__(
        self,
        socket_path: str = DEFAULT_SOCKET,
        *,
        backend: Optional[Backend] = None,
        allowed_roots: Sequence[str] = DEFAULT_ALLOWED_ROOTS,
        memory_budget_mb: int = 1024,
        max_clients: int = 32,
        max_pending_per_client: int = 8,
        max_concurrent_models: int = MAX_CONCURRENT_MODELS,
        socket_mode: int = 0o660,
        authorizer=None,
        client_idle_timeout: float = 60.0,
    ) -> None:
        self.socket_path = os.path.abspath(socket_path)
        self.backend: Backend = backend or RknnBackend()
        self.allowed_roots = tuple(os.path.realpath(root) for root in allowed_roots)
        self.memory_budget_mb = int(memory_budget_mb)
        self.max_clients = int(max_clients)
        self.socket_mode = int(socket_mode)
        self.client_idle_timeout = float(client_idle_timeout)
        self.authorizer = authorizer if authorizer is not None else RegistryAuthorizer()
        if (
            self.memory_budget_mb <= 0
            or self.max_clients <= 0
            or not np.isfinite(self.client_idle_timeout)
            or self.client_idle_timeout <= 0
        ):
            raise ValueError("memory budget and max_clients must be positive")
        self._lock = threading.RLock()
        self._driver_lock = threading.RLock()
        self._models: dict[str, _Model] = {}
        self._clients: dict[str, _Client] = {}
        self._threads: set[threading.Thread] = set()
        self._connections: set[socket.socket] = set()
        self._listener: Optional[socket.socket] = None
        self._stopping = threading.Event()
        self._closed = False
        self._fault: Optional[str] = None
        self.scheduler = FairScheduler(max_pending_per_client=max_pending_per_client,
                                       max_concurrent_models=max_concurrent_models)

    def _record_native_fault(self, exc: BaseException, *, operation: str) -> str:
        """Publish a fail-closed backend quarantine through service status.

        ``RknnBackend`` deliberately retains the process-local mutex and flock
        when native teardown becomes uncertain.  Once that happens, attempting
        another model release would merely wait for the retained mutex and can
        turn daemon shutdown into N models times the lock timeout.  Recording a
        single authoritative fault lets every remaining path stop before it
        re-enters the driver; process exit is then the final fence.
        """
        coordinator = getattr(self.backend, "coordinator", None)
        quarantine = getattr(coordinator, "fault", None)
        reason = str(quarantine or f"{type(exc).__name__}: {exc}")
        message = f"{operation}: {reason}"
        with self._lock:
            if self._fault is None:
                self._fault = message
            return self._fault

    def start(self) -> None:
        with self._lock:
            if self._closed:
                raise RuntimeError("inference service has already been closed")
            if self._listener is not None:
                return
            os.makedirs(os.path.dirname(self.socket_path), mode=0o755, exist_ok=True)
            try:
                st = os.lstat(self.socket_path)
            except FileNotFoundError:
                pass
            else:
                if not stat_is_socket(st.st_mode):
                    raise RuntimeError(
                        f"refusing to replace non-socket path {self.socket_path}"
                    )
                os.unlink(self.socket_path)
            listener = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
            try:
                listener.bind(self.socket_path)
                os.chmod(self.socket_path, self.socket_mode)
                listener.listen(self.max_clients)
                listener.settimeout(0.5)
            except BaseException:
                listener.close()
                raise
            self._listener = listener

    def serve_forever(self) -> None:
        self.start()
        while not self._stopping.is_set():
            collect = getattr(self.backend, "collect_pending", None)
            if callable(collect):
                collect()
            listener = self._listener
            if listener is None:
                break
            try:
                conn, _ = listener.accept()
            except socket.timeout:
                continue
            except OSError:
                if self._stopping.is_set():
                    break
                raise
            with self._lock:
                if len(self._connections) >= self.max_clients:
                    try:
                        send_message(conn, _error("resource_busy", "too many clients"))
                    finally:
                        conn.close()
                    continue
                self._connections.add(conn)
            thread = threading.Thread(
                target=self._serve_connection,
                args=(conn,),
                name="inferenced-client",
                daemon=True,
            )
            with self._lock:
                self._threads.add(thread)
            thread.start()

    def request_stop(self) -> None:
        """Ask the accept loop to exit; safe for a Python signal handler."""

        self._stopping.set()

    def close(self) -> None:
        with self._lock:
            if self._closed:
                return
            self._closed = True
            self._stopping.set()
            listener, self._listener = self._listener, None
        if listener is not None:
            listener.close()
        self.scheduler.close()
        with self._lock:
            clients = list(self._clients.values())
            connections = list(self._connections)
        for conn in connections:
            try:
                conn.shutdown(socket.SHUT_RDWR)
            except OSError:
                pass
            try:
                conn.close()
            except OSError:
                pass
        for client in clients:
            self._drop_client(client)
        with self._lock:
            threads = list(self._threads)
        for thread in threads:
            if thread is not threading.current_thread():
                thread.join(timeout=2.0)
        with self._driver_lock:
            with self._lock:
                models = list(self._models.values())
                self._models.clear()
            for model in models:
                try:
                    self.backend.release(model.handle)
                except BaseException as exc:
                    # Shutdown remains best-effort; the process lifetime is the
                    # final driver fence if a vendor release fails.  Do not try
                    # another release: a real backend retains its local mutex
                    # and flock on this exact failure by design.
                    self._record_native_fault(exc, operation="shutdown release failed")
                    break
        finish = getattr(self.backend, "response_finished", None)
        if callable(finish):
            finish()
        collect = getattr(self.backend, "collect_pending", None)
        if callable(collect):
            collect(force=True)
        try:
            if stat_is_socket(os.lstat(self.socket_path).st_mode):
                os.unlink(self.socket_path)
        except FileNotFoundError:
            pass

    def _peercred(self, conn: socket.socket) -> tuple[int, int, int]:
        if not hasattr(socket, "SO_PEERCRED"):
            return os.getpid(), os.getuid(), os.getgid()
        raw = conn.getsockopt(socket.SOL_SOCKET, socket.SO_PEERCRED, struct.calcsize("3i"))
        return struct.unpack("3i", raw)

    def _serve_connection(self, conn: socket.socket) -> None:
        client: Optional[_Client] = None
        try:
            # A connected peer must complete hello promptly; otherwise a handful
            # of silent sockets could consume every daemon client/thread slot.
            conn.settimeout(min(5.0, self.client_idle_timeout))
            header, tensors = recv_message(conn)
            if tensors or header.get("op") != "hello":
                raise ProtocolError("first message must be a tensor-free hello")
            app_id = header.get("app_id")
            instance_id = header.get("instance_id")
            if not isinstance(app_id, str) or not _IDENTIFIER.fullmatch(app_id):
                raise ProtocolError("invalid app_id")
            if not isinstance(instance_id, str) or not _IDENTIFIER.fullmatch(instance_id):
                raise ProtocolError("invalid instance_id")
            generation = header.get("generation", 0)
            if (
                not isinstance(generation, int)
                or isinstance(generation, bool)
                or not 0 <= generation <= (1 << 63) - 1
            ):
                raise ProtocolError("invalid generation")
            control_only = header.get("control_only", False)
            if not isinstance(control_only, bool):
                raise ProtocolError("control_only must be a boolean")
            pid, uid, gid = self._peercred(conn)
            authorization = None
            if control_only:
                # appmgr and init readiness probes need only status/ping.  They do
                # not gain a model-loading identity from caller-provided strings.
                canonical_app = "control"
                canonical_instance = f"peer-{pid}"
                canonical_generation = 0
            else:
                authorization = self.authorizer.authorize(
                    peer_pid=pid,
                    peer_uid=uid,
                    peer_gid=gid,
                    claimed_app=app_id,
                    claimed_instance=instance_id,
                    claimed_generation=generation,
                )
                canonical_app = authorization.app_id
                canonical_instance = authorization.instance_id
                canonical_generation = authorization.generation
            client = _Client(
                uuid.uuid4().hex,
                canonical_app,
                canonical_instance,
                canonical_generation,
                pid,
                uid,
                gid,
                authorization,
            )
            with self._lock:
                self._clients[client.id] = client
            send_message(
                conn,
                {
                    "ok": True,
                    "op": "hello",
                    "request_id": header.get("request_id"),
                    "capabilities": {
                        "multi_model": True,
                        "scheduler": "aging-priority-fair-v1",
                        "memory_budget_mb": self.memory_budget_mb,
                        "max_clients": self.max_clients,
                        "authorized": authorization is not None,
                        "shared_io": (SHARED_IO_VERSION if callable(getattr(
                            self.backend, "open_shared_io", None)) else None),
                    },
                },
            )
            if authorization is None:
                # Control/probe peers never own model state, so retaining the
                # idle deadline prevents abandoned status sockets from filling
                # the bounded client/thread pool.  An authenticated model
                # client is different: staged pipelines (for example PPOCR's
                # detector and recognizer) may legitimately leave one model
                # quiet for minutes.  Keep that generation-bound connection
                # until EOF/HUP instead of treating inactivity as failure.
                conn.settimeout(self.client_idle_timeout)
            else:
                # Blocking here holds neither _lock nor _driver_lock.  The
                # socket still counts against max_clients, close() wakes the
                # recv with shutdown(), and every later operation revalidates
                # the appmgr authorization in _dispatch (and again at RKNN
                # admission for infer), so an idle fd is not a bearer bypass.
                conn.settimeout(None)
            while not self._stopping.is_set():
                try:
                    request, tensors = recv_message(conn)
                except EOFError:
                    break
                try:
                    response, outputs = self._dispatch(client, request, tensors)
                    fds = response.pop("_send_fds", ())
                    send_message(conn, response, outputs)
                    if fds:
                        send_fds(conn, fds)
                finally:
                    # Authorized model connections may be idle for minutes.
                    # Drop this request's payload before blocking on the next
                    # recv, including failed sends. Shared DMA allocations stay
                    # owned by client.shared_io until unload/disconnect.
                    request = tensors = response = outputs = fds = None
                    finish = getattr(self.backend, "response_finished", None)
                    if callable(finish):
                        finish()
        except (EOFError, BrokenPipeError, ConnectionResetError):
            pass
        except ProtocolError as exc:
            try:
                send_message(conn, _error("protocol_error", str(exc)))
            except OSError:
                pass
        except AuthorizationPending as exc:
            try:
                send_message(
                    conn,
                    _error("authorization_pending", str(exc), retryable=True),
                )
            except OSError:
                pass
        except AuthorizationError as exc:
            try:
                send_message(conn, _error("unauthorized", str(exc)))
            except OSError:
                pass
        except OSError:
            pass
        finally:
            if client is not None:
                self._drop_client(client)
            finish = getattr(self.backend, "response_finished", None)
            if callable(finish):
                finish()
            conn.close()
            with self._lock:
                self._connections.discard(conn)
                self._threads.discard(threading.current_thread())

    def _dispatch(
        self, client: _Client, request: Mapping[str, Any], tensors: list[np.ndarray]
    ) -> tuple[dict, list[np.ndarray]]:
        op = request.get("op")
        request_id = request.get("request_id")
        try:
            if client.authorization is None and op not in {"status", "ping"}:
                raise AuthorizationError(
                    "control-only inference connection cannot access models"
                )
            if client.authorization is not None and op != "unload":
                # An accepted Unix socket is not a perpetual bearer credential.
                # Detect appmgr's atomic unlink/replace and a dead/reused PID
                # before every operation, including already-queued workloads.
                #
                # ``unload`` is deliberately the sole exception: it can only
                # discard an alias already owned by this established client and
                # therefore cannot load/infer or regain authority.  Accepting a
                # late/repeated unload after revocation lets cooperative cleanup
                # remain idempotent across stop races while the missing record
                # continues to fence every capability-bearing operation.
                self.authorizer.validate(client.authorization)
            if self._fault and op not in {"status", "ping"}:
                return _error(
                    "service_faulted",
                    self._fault,
                    retryable=False,
                ), []
            if op == "load":
                if tensors:
                    raise ValueError("load does not accept tensors")
                payload = self._load(client, request)
            elif op == "open_shared_io":
                if tensors:
                    raise ValueError("open_shared_io does not accept tensors")
                payload = self._open_shared_io(client, request)
            elif op == "infer_shared":
                if tensors:
                    raise ValueError("infer_shared does not accept tensor payloads")
                alias = str(request.get("alias") or "")
                channel = client.shared_io.get(alias)
                if (channel is None or channel.poisoned
                        or request.get("token") != channel.token
                        or type(request.get("sequence")) is not int
                        or request["sequence"] != channel.sequence + 1):
                    raise ValueError("invalid shared IO ownership or sequence")
                channel.sequence = request["sequence"]
                try:
                    payload = self._infer(client, request, [channel.input], shared=channel)
                except BaseException:
                    # A deadline may expire while RKNN is still accessing this
                    # allocation. Never authorize its reuse after an error.
                    channel.poisoned = True
                    self.scheduler.cancel_client(client.id)
                    raise
                payload.pop("outputs")
                payload.update(token=channel.token, sequence=channel.sequence)
            elif op == "infer":
                payload = self._infer(client, request, tensors)
                outputs = payload.pop("outputs")
                return {"ok": True, "op": op, "request_id": request_id, **payload}, outputs
            elif op == "unload":
                if tensors:
                    raise ValueError("unload does not accept tensors")
                payload = self._unload(client, str(request.get("alias") or ""))
            elif op == "status":
                if tensors:
                    raise ValueError("status does not accept tensors")
                payload = self.status()
            elif op == "ping":
                payload = {"time_monotonic": time.monotonic()}
            else:
                raise ValueError(f"unknown operation {op!r}")
            return {"ok": True, "op": op, "request_id": request_id, **payload}, []
        except QueueFullError as exc:
            return _error("queue_full", str(exc), retryable=True), []
        except DeadlineExceededError as exc:
            return _error("deadline_exceeded", str(exc), retryable=True), []
        except AuthorizationError as exc:
            return _error("unauthorized", str(exc), retryable=False), []
        except FileNotFoundError as exc:
            return _error("model_not_found", str(exc)), []
        except PermissionError as exc:
            return _error("model_path_denied", str(exc)), []
        except MemoryError as exc:
            return _error("memory_budget_exceeded", str(exc), retryable=True), []
        except (KeyError, TypeError, ValueError, ProtocolError) as exc:
            return _error("invalid_request", str(exc)), []
        except BaseException as exc:
            coordinator = getattr(self.backend, "coordinator", None)
            if getattr(coordinator, "fault", None):
                self._record_native_fault(exc, operation=f"{op or 'request'} failed")
            return _error(
                "inference_failed",
                f"{type(exc).__name__}: {exc}",
                retryable=True,
            ), []

    def _load(self, client: _Client, request: Mapping[str, Any]) -> dict:
        alias = request.get("alias")
        if not isinstance(alias, str) or not _IDENTIFIER.fullmatch(alias):
            raise ValueError("invalid model alias")
        if alias in client.aliases:
            raise ValueError("model alias is already loaded")
        if client.authorization is None:
            raise AuthorizationError("model loading requires an app authorization")
        requested_path = request.get("path")
        if not isinstance(requested_path, (str, bytes, os.PathLike)):
            raise ValueError("model path must be path-like")
        policy = self.authorizer.authorize_model(
            client.authorization, os.fspath(requested_path)
        )

        # Client-provided digest, reservation, priority, frame-rate and
        # ModelSpec are deliberately not policy inputs.  They are retained in
        # the wire shape for Kit compatibility, but the installed manifest and
        # platform calculations are the only authority here.
        path = policy.path
        memory_mb = policy.memory_mb
        priority = policy.priority
        max_fps = policy.max_fps
        spec = {
            "name": policy.artifact_id,
            "core_mask": None,
            "inputs": [dict(item) for item in policy.inputs],
            "outputs": [],
        }
        spec_key = json.dumps(spec, sort_keys=True, separators=(",", ":"))
        key = f"{policy.sha256}:{hashlib.sha256(spec_key.encode()).hexdigest()}"
        owner = (client.id, alias)
        with self._driver_lock:
            with self._lock:
                model = self._models.get(key)
                used_mb = (sum(item.memory_mb for item in self._models.values())
                           + self._shared_bytes() / (1024 * 1024))
                if model is None and used_mb + memory_mb > self.memory_budget_mb:
                    raise MemoryError(
                        f"model needs {memory_mb} MiB; {used_mb}/{self.memory_budget_mb} MiB reserved"
                    )
                identity = (
                    client.app_id,
                    client.instance_id,
                    client.generation,
                )
                instance_keys = {
                    model_key
                    for other in self._clients.values()
                    if (other.app_id, other.instance_id, other.generation) == identity
                    for model_key in other.aliases.values()
                }
                app_reserved_mb = sum(
                    self._models[model_key].memory_mb
                    for model_key in instance_keys
                    if model_key in self._models
                )
                app_reserved_mb += self._shared_bytes(client) / (1024 * 1024)
                if (
                    key not in instance_keys
                    and app_reserved_mb + memory_mb
                    > client.authorization.memory_limit_mb
                ):
                    raise MemoryError(
                        f"app model needs {memory_mb} MiB; "
                        f"{app_reserved_mb}/{client.authorization.memory_limit_mb} "
                        "MiB reserved for this generation"
                    )
            if model is None:
                fd, actual = _open_verified_model(policy)
                try:
                    handle = self.backend.load(f"/proc/self/fd/{fd}", spec)
                finally:
                    os.close(fd)
                model = _Model(
                    key=key,
                    path=path,
                    sha256=actual,
                    memory_mb=memory_mb,
                    priority=priority,
                    max_fps=max_fps,
                    spec_key=spec_key,
                    handle=handle,
                    inputs=policy.inputs,
                )
                with self._lock:
                    # The lifecycle mutex serializes cache load/unload; never
                    # call native release while holding the metadata lock.
                    self._models[key] = model
            with self._lock:
                model.aliases.add(owner)
                client.aliases[alias] = key
        return {
            "alias": alias,
            "model_key": key,
            "sha256": policy.sha256,
            "memory_mb": memory_mb,
            "priority": priority,
            "max_fps": max_fps,
            "shared_references": len(model.aliases),
        }

    def _shared_bytes(self, client=None):
        def same_instance(other):
            return (client is None or
                    (other.app_id, other.instance_id, other.generation) ==
                    (client.app_id, client.instance_id, client.generation))
        return sum(channel.size for other in self._clients.values()
                   if same_instance(other) for channel in other.shared_io.values())

    def _check_shared_budget(self, client, size):
        if not 0 < size <= MAX_MESSAGE_BYTES:
            raise MemoryError("shared IO allocation exceeds transport policy")
        mib = 1024 * 1024
        total = sum(model.memory_mb * mib for model in self._models.values())
        if total + self._shared_bytes() + size > self.memory_budget_mb * mib:
            raise MemoryError("shared IO exceeds service memory budget")
        identity = (client.app_id, client.instance_id, client.generation)
        keys = {key for other in self._clients.values()
                if (other.app_id, other.instance_id, other.generation) == identity
                for key in other.aliases.values()}
        reserved = sum(self._models[key].memory_mb * mib for key in keys
                       if key in self._models)
        if reserved + self._shared_bytes(client) + size > client.authorization.memory_limit_mb * mib:
            raise MemoryError("shared IO exceeds application memory budget")

    def _open_shared_io(self, client, request):
        # Channel allocation/rebinding mutates the cached context even when a
        # different client owns its current buffers. Drain that context first.
        with self._driver_lock:
            with self._lock:
                model = self._models.get(client.aliases.get(str(request.get("alias") or "")))
                if model is None:
                    raise KeyError("model alias is not loaded")
            with model.operation_lock:
                return self._open_shared_io_locked(client, request)

    def _open_shared_io_locked(self, client, request):
        alias = str(request.get("alias") or "")
        if request.get("version") != SHARED_IO_VERSION:
            raise ValueError("unsupported shared IO version")
        with self._driver_lock:
            self.authorizer.validate(client.authorization)
            with self._lock:
                model = self._models.get(client.aliases.get(alias))
                if model is None:
                    raise KeyError("model alias is not loaded")
                if alias in client.shared_io:
                    raise ValueError("shared IO is already open for this alias")
                size_fn = getattr(self.backend, "shared_io_size", None)
                estimate = size_fn(model.handle) if callable(size_fn) else 0
                if not estimate:
                    return {"shared_io": None, "reason": "model_unsupported"}
                try:
                    self._check_shared_budget(client, estimate)
                except MemoryError:
                    # This optimization must not make an otherwise admitted
                    # application fail to start under a small memory budget.
                    return {"shared_io": None, "reason": "memory_budget"}
            try:
                input_buffer, outputs = self.backend.open_shared_io(model.handle)
            except (MemoryError, _BoundIOUnavailable):
                if getattr(model.handle, "native_cleanup_failed", False):
                    raise
                return {"shared_io": None, "reason": "allocation_unavailable"}
            channel = _SharedIO(input_buffer, outputs)
            try:
                if not 2 <= 1 + len(outputs) <= MAX_TENSORS:
                    raise MemoryError("too many shared IO buffers")
                with self._lock:
                    self._check_shared_budget(client, channel.size)
                    client.shared_io[alias] = channel
            except MemoryError:
                self.backend.close_shared_io(model.handle, channel)
                return {"shared_io": None, "reason": "memory_budget"}
            except BaseException:
                self.backend.close_shared_io(model.handle, channel)
                raise
            return {"shared_io": channel.describe(),
                    "_send_fds": [item.fd for item in [input_buffer, *outputs]]}

    def _infer(
        self, client: _Client, request: Mapping[str, Any], tensors: list[np.ndarray],
        *, shared=None,
    ) -> dict:
        alias = str(request.get("alias") or "")
        timeout_ms = request.get("timeout_ms", 30000)
        if not isinstance(timeout_ms, int) or isinstance(timeout_ms, bool) or not 1 <= timeout_ms <= 300000:
            raise ValueError("timeout_ms must be an integer in 1..300000")
        with self._lock:
            key = client.aliases.get(alias)
            model = self._models.get(key) if key else None
        if model is None:
            raise KeyError("model alias is not loaded")
        if model.inputs:
            if len(tensors) != len(model.inputs):
                raise ValueError(
                    f"authorized model expects {len(model.inputs)} tensors, "
                    f"got {len(tensors)}"
                )
            for index, (tensor, contract) in enumerate(zip(tensors, model.inputs)):
                expected_shape = tuple(int(value) for value in contract["shape"])
                expected_dtype = np.dtype(str(contract["dtype"]))
                if tuple(tensor.shape) != expected_shape or np.dtype(tensor.dtype) != expected_dtype:
                    raise ValueError(
                        f"tensor {index} has shape/dtype {tensor.shape}/{tensor.dtype}; "
                        f"authorized contract is {expected_shape}/{expected_dtype}"
                    )
        deadline = time.monotonic() + timeout_ms / 1000.0
        queued_at = time.monotonic()
        timings = {}
        elapsed_ms = [0.0]

        def validate_admission():
            if client.authorization is None:
                raise AuthorizationError("inference authorization is missing")
            self.authorizer.validate(client.authorization)
            with self._lock:
                if self._fault:
                    raise RuntimeError(f"inference service is faulted: {self._fault}")
                if client.closing or self._stopping.is_set():
                    raise RuntimeError("inference client or service is stopping")
                if self._models.get(model.key) is not model:
                    raise RuntimeError("model was unloaded before inference")
                if (client.aliases.get(alias) != model.key
                        or (client.id, alias) not in model.aliases):
                    raise RuntimeError("model alias was unloaded before inference")
                if shared is not None and (
                    client.shared_io.get(alias) is not shared or shared.poisoned
                ):
                    raise RuntimeError("shared IO was closed before inference")
            if time.monotonic() >= deadline:
                raise DeadlineExceededError("inference deadline expired before native execution")

        def execute():
            started = time.monotonic()
            timings["queue"] = (started - queued_at) * 1000.0
            try:
                with model.operation_lock:
                    validate_admission()
                    admission = getattr(self.backend, "admission", None)
                    with admission(validate_admission) if callable(admission) else nullcontext():
                        if shared is None:
                            outputs = self.backend.infer(model.handle, tensors)
                        else:
                            timings.update(self.backend.infer_shared_io(model.handle, shared) or {})
                            outputs = []
                    model.next_allowed = (
                        time.monotonic() + 1.0 / model.max_fps if model.max_fps > 0 else 0.0
                    )
                return [np.asarray(value) for value in outputs]
            except BaseException:
                model.failures += 1
                raise
            finally:
                elapsed = (time.monotonic() - started) * 1000.0
                elapsed_ms[0] = elapsed
                model.calls += 1
                model.last_ms = elapsed
                model.total_ms += elapsed

        job = ScheduledJob(
            client_id=client.id,
            fairness_id=(
                f"{client.app_id}:{client.instance_id}:{client.generation}"
            ),
            priority=model.priority,
            deadline=deadline,
            execute=execute,
            ready_at=lambda: model.next_allowed,
            cleanup=(self.backend.output_cleanup(model.handle)
                     if callable(getattr(self.backend, "output_cleanup", None)) else None),
            concurrency_key=model.key,
        )
        self.scheduler.submit(job)
        outputs = job.result(timeout=timeout_ms / 1000.0 + 1.0)
        return {"outputs": outputs, "model_key": model.key,
                "latency_ms": elapsed_ms[0], "timings_ms": timings}

    def _unload(self, client: _Client, alias: str) -> dict:
        with self._driver_lock:
            with self._lock:
                model = self._models.get(client.aliases.get(alias))
            if model is None:
                return self._unload_locked(client, alias)
            # Includes jobs whose caller has timed out: the model/IO must stay
            # alive until the native call (not merely its response) has ended.
            with model.operation_lock:
                return self._unload_locked(client, alias)

    def _unload_locked(self, client: _Client, alias: str) -> dict:
        if not alias:
            raise ValueError("missing model alias")
        owner = (client.id, alias)
        with self._driver_lock:
            with self._lock:
                key = client.aliases.get(alias)
                model = self._models.get(key) if key else None
                channel = client.shared_io.get(alias)
                if channel is not None:
                    channel.poisoned = True
            if channel is not None and model is not None:
                self.backend.close_shared_io(model.handle, channel)
                with self._lock:
                    client.shared_io.pop(alias, None)
            with self._lock:
                if model is None or owner not in model.aliases:
                    client.aliases.pop(alias, None)
                    return {"alias": alias, "released": False}
                release = len(model.aliases) == 1
                if not release:
                    model.aliases.discard(owner)
                    client.aliases.pop(alias, None)
                    return {"alias": alias, "released": False}
            try:
                self.backend.release(model.handle)
            except BaseException as exc:
                with self._lock:
                    self._fault = (
                        f"native model teardown failed for {model.path}: "
                        f"{type(exc).__name__}: {exc}"
                    )
                # Keep model+alias references intact.  A backend using the
                # driver coordinator also retains the cross-process flock, so
                # no other context can enter uncertain native state.
                raise
            with self._lock:
                if self._models.get(model.key) is model:
                    self._models.pop(model.key, None)
                model.aliases.discard(owner)
                client.aliases.pop(alias, None)
        return {"alias": alias, "released": True}

    def _drop_client(self, client: _Client) -> None:
        with self._lock:
            client.closing = True
        self.scheduler.cancel_client(client.id)
        for alias in list(client.aliases):
            try:
                self._unload(client, alias)
            except BaseException as exc:
                self._record_native_fault(exc, operation="client cleanup failed")
                break
        with self._lock:
            self._clients.pop(client.id, None)

    def status(self) -> dict:
        scheduling = self.scheduler.status()
        backend_name = getattr(self.backend, "backend_name", None)
        with self._lock:
            models = [
                {
                    "key": item.key,
                    "backend": backend_name(item.handle) if callable(backend_name) else None,
                    "sha256": item.sha256,
                    "memory_mb": item.memory_mb,
                    "priority": item.priority,
                    "max_fps": item.max_fps,
                    "references": len(item.aliases),
                    "owners": [
                        {"app_id": client.app_id, "instance_id": client.instance_id,
                         "generation": client.generation}
                        for client in self._clients.values()
                        if any(alias[0] == client.id for alias in item.aliases)
                    ],
                    "calls": item.calls,
                    "failures": item.failures,
                    "last_ms": item.last_ms,
                    "average_ms": item.total_ms / item.calls if item.calls else 0.0,
                }
                for item in self._models.values()
            ]
            return {
                "state": (
                    "stopping"
                    if self._stopping.is_set()
                    else ("faulted" if self._fault else "running")
                ),
                "fault": self._fault,
                "clients": len(self._clients),
                "models": models,
                "memory_budget_mb": self.memory_budget_mb,
                "memory_reserved_mb": sum(item.memory_mb for item in self._models.values()),
                "shared_io_reserved_bytes": self._shared_bytes(),
                **scheduling,
            }

    def __enter__(self) -> "InferenceService":
        self.start()
        return self

    def __exit__(self, exc_type, exc, traceback) -> bool:
        self.close()
        return False


def stat_is_socket(mode: int) -> bool:
    import stat

    return stat.S_ISSOCK(mode)


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description="reCamera multi-model inference service")
    parser.add_argument("--socket", default=DEFAULT_SOCKET)
    parser.add_argument("--memory-mb", type=int, default=1024)
    parser.add_argument("--max-concurrent-models", type=int,
                        choices=range(1, MAX_CONCURRENT_MODELS + 1),
                        default=MAX_CONCURRENT_MODELS,
                        help="independent model contexts in flight (default: 4; 1 for serial mode)")
    parser.add_argument(
        "--authorization-dir",
        default=None,
        help="root-owned appmgr launch registry (default: /run/recamera/inference-authorizations)",
    )
    parser.add_argument(
        "--allowed-root",
        action="append",
        dest="allowed_roots",
        help="model root allowed for clients (repeatable)",
    )
    args = parser.parse_args(argv)
    service = InferenceService(
        args.socket,
        allowed_roots=args.allowed_roots or DEFAULT_ALLOWED_ROOTS,
        memory_budget_mb=args.memory_mb,
        max_concurrent_models=args.max_concurrent_models,
        authorizer=RegistryAuthorizer(root=args.authorization_dir),
    )
    previous_handlers = {}

    def stop_handler(_signum, _frame):
        service.request_stop()

    for signum in (signal.SIGTERM, signal.SIGINT):
        previous_handlers[signum] = signal.signal(signum, stop_handler)
    try:
        service.serve_forever()
    finally:
        service.close()
        for signum, handler in previous_handlers.items():
            signal.signal(signum, handler)
    return 0


__all__ = [
    "DEFAULT_ALLOWED_ROOTS",
    "DEFAULT_SOCKET",
    "FakeBackend",
    "InferenceService",
    "RknnBackend",
    "main",
]
