"""Base types and non-blocking single-worker FIFO MQTT transport helper."""
from __future__ import annotations

import abc
import collections
import json
import logging
import socket
import threading
import time
from dataclasses import dataclass, field
from typing import Any, Callable

LOG = logging.getLogger("vision-generic.profile")
DEFAULT_MAX_QUEUE = 256
DEFAULT_MAX_QUEUE_BYTES = 4 * 1024 * 1024
_UNCONNECTED = object()


def _capture_client_conn(client: Any) -> tuple[Any, int]:
    """Return (conn_obj, client_gen) for real MqttClient, (None, -1) for fakes, or (_UNCONNECTED, -1)."""
    if all(hasattr(client, a) for a in ("_lock", "_conn", "_gen", "_drop")):
        with client._lock:
            if client._conn is None:
                return _UNCONNECTED, -1
            return client._conn, client._gen
    return None, -1


def _close_sock(sock: socket.socket) -> None:
    for op in (lambda s: s.shutdown(socket.SHUT_RDWR), lambda s: s.close()):
        try:
            op(sock)
        except OSError:
            pass


def _abort_connection(conn: Any, timeout: float = 0.2) -> None:
    """Shut down and close an _MqttConnection socket without sending MQTT DISCONNECT."""
    sock = getattr(conn, "_sock", None)
    send_lock = getattr(conn, "_send_lock", None)
    if send_lock is not None and send_lock.acquire(timeout=min(max(timeout, 0.05), 0.1)):
        try:
            sock, conn._sock = conn._sock, None
        finally:
            send_lock.release()
        if sock is not None:
            _close_sock(sock)
        return
    if sock is None:
        return
    try:
        sock.shutdown(socket.SHUT_RDWR)
    except OSError:
        pass
    if send_lock is not None and send_lock.acquire(timeout=min(max(timeout, 0.05), 0.2)):
        try:
            sock, conn._sock = conn._sock, None
        finally:
            send_lock.release()
        if sock is not None:
            try:
                sock.close()
            except OSError:
                pass


def _abort_conn_only(client: Any, conn: Any, timeout: float = 0.2) -> None:
    """Detach one failed connection from MqttClient and abort it without DISCONNECT."""
    with client._lock:
        if client._conn is conn:
            client._conn = None
            client._connected.clear()
    _abort_connection(conn, timeout=timeout)


def _abort_mqtt_client(client: Any, timeout: float) -> None:
    """Stop MqttClient without sending MQTT DISCONNECT so broker LWT can fire."""
    if callable(getattr(client, "abort", None)):
        client.abort()
        return
    if not all(hasattr(client, a) for a in ("_lifecycle", "_lock", "_stop", "_gen", "_conn", "_connected", "_thread")):
        LOG.warning("goodbye status not confirmed before timeout; skipping graceful DISCONNECT so broker LWT can fire")
        return
    LOG.warning("goodbye status not confirmed before timeout; aborting MQTT socket without DISCONNECT")
    with client._lifecycle:
        with client._lock:
            client._stop.set()
            client._gen += 1
            conn = client._conn
            client._conn = None
            client._connected.clear()
            thread = client._thread
        if conn is not None:
            _abort_connection(conn, timeout=timeout)
        if thread is not None and thread is not threading.current_thread():
            thread.join(timeout=timeout)
            if not thread.is_alive():
                client._thread = None


def now_ms() -> int:
    return int(time.time() * 1000)


@dataclass
class FrameContext:
    """Single-frame L2 output passed from VisionGenericApp to an L3 OutputProfile."""

    frame_id: int
    src_w: int
    src_h: int
    wall_ms: int
    t_mono_s: float
    inference_ms: float
    pipeline_ms: float
    detections: list[dict[str, Any]]
    tracks: list[dict[str, Any]]
    removed: list[int]
    events: list[dict[str, Any]]
    states: dict[str, Any]
    health: dict[str, Any]
    frame_rgb: Any = None
    extra: dict[str, Any] = field(default_factory=dict)


class OutputProfile(abc.ABC):
    """Thin L3 protocol adapter over libvb_algo_c.so results."""

    name: str = "base"

    @abc.abstractmethod
    def connect(self) -> None: ...

    @abc.abstractmethod
    def emit_frame(self, ctx: FrameContext) -> list[tuple[str, dict[str, Any]]]: ...

    def publish_status_if_due(self) -> None:
        return None

    def on_config_reload(self, vb_config: dict[str, Any]) -> None:
        return None

    @abc.abstractmethod
    def shutdown(self) -> None: ...


class BoundedMqttPublisher:
    """Non-blocking FIFO MQTT publisher with byte-bounded queue and single writer thread."""

    def __init__(
        self,
        *,
        host: str,
        port: int = 1883,
        username: str = "",
        password: str = "",
        client_id: str = "vision-generic",
        keepalive: int = 30,
        will_topic: str = "",
        will_payload: bytes = b"",
        will_qos: int = 1,
        will_retain: bool = True,
        max_queue: int = DEFAULT_MAX_QUEUE,
        max_queue_bytes: int = DEFAULT_MAX_QUEUE_BYTES,
        on_connect: Callable[[Any], None] | None = None,
        on_message: Callable[[str, bytes], None] | None = None,
        subscriptions: tuple[tuple[str, int], ...] = (),
        client_factory: Callable[..., Any] | None = None,
    ) -> None:
        self.host, self.port = (host or "").strip(), int(port)
        self.max_queue = max(1, int(max_queue))
        self.max_queue_bytes = max(1, int(max_queue_bytes))
        self.dropped = self.published = self._queued_bytes = 0
        self._queue: collections.deque[tuple[str, bytes, int, bool, bool, int, bool]] = collections.deque()
        self._pending_status: tuple[str, bytes, int, bool, int] | None = None
        self._lock = threading.Lock()
        self._cond = threading.Condition(self._lock)
        self._tx_lock = threading.Lock()
        self._connected = self._closing = self._stopped = self._in_flight = False
        self._expect_goodbye = self._goodbye_sent = False
        self._has_will = bool(will_topic)
        self._conn_gen = 0
        self._conn_obj: Any = None
        self._client_gen = -1
        self._user_on_connect = on_connect
        self._worker: threading.Thread | None = None
        self._client = None
        if not self.host:
            return
        if client_factory is None:
            from kit.adapters.mqtt_sink import MqttClient

            client_factory = MqttClient
        self._client = client_factory(
            self.host, self.port, client_id=client_id, keepalive=int(keepalive),
            username=username, password=password if username else "",
            will_topic=will_topic, will_payload=will_payload,
            will_qos=will_qos, will_retain=will_retain,
            on_connect=self._handle_connect, on_message=on_message,
            logger=lambda msg: LOG.info("mqtt: %s", msg),
        )
        for topic, qos in subscriptions:
            self._client.subscribe(topic, qos=qos)
        self._install_drop_guard()

    def _should_suppress_disconnect(self) -> bool:
        with self._cond:
            return (self._has_will or self._expect_goodbye) and not self._goodbye_sent

    def _install_drop_guard(self) -> None:
        client = self._client
        if client is None or not all(hasattr(client, a) for a in ("_lock", "_conn", "_connected", "_drop")):
            return
        orig_drop = client._drop

        def _guarded_drop(conn: Any) -> None:
            if self._should_suppress_disconnect():
                _abort_conn_only(client, conn)
                return
            orig_drop(conn)

        client._drop = _guarded_drop

    @property
    def enabled(self) -> bool:
        return self._client is not None

    def connect(self) -> None:
        """Start background writer and non-blocking MQTT connect."""
        if self._client is None:
            return
        with self._cond:
            if self._worker is None:
                self._worker = threading.Thread(target=self._run_worker, daemon=True, name="vg-mqtt-pub")
                self._worker.start()
        try:
            self._client.connect(blocking=False)
        except Exception as exc:
            LOG.warning("mqtt connect start failed (%s)", exc)

    def _pop_one_transient_locked(self, *, from_front: bool = True) -> bool:
        it = enumerate(self._queue) if from_front else reversed(list(enumerate(self._queue)))
        for idx, queued in it:
            if not queued[4]:
                del self._queue[idx]
                self._queued_bytes -= len(queued[1])
                self.dropped += 1
                return True
        return False

    def _enqueue_locked(self, item: tuple[str, bytes, int, bool, bool, int, bool], *, front: bool = False) -> bool:
        size = len(item[1])
        if size > self.max_queue_bytes:
            self.dropped += 1
            return False
        if not item[4]:
            # Transient items (detections/snapshots) must never evict durable alerts.
            dur_count = sum(1 for q in self._queue if q[4])
            dur_bytes = sum(len(q[1]) for q in self._queue if q[4])
            if dur_count >= self.max_queue or dur_bytes + size > self.max_queue_bytes:
                self.dropped += 1
                return False
            while self._queue and (len(self._queue) >= self.max_queue or self._queued_bytes + size > self.max_queue_bytes):
                if not self._pop_one_transient_locked(from_front=not front):
                    self.dropped += 1
                    return False
        else:
            # Durable items evict transients first before dropping any durable item.
            while self._queue and (len(self._queue) >= self.max_queue or self._queued_bytes + size > self.max_queue_bytes):
                if not self._pop_one_transient_locked(from_front=not front):
                    removed = self._queue.pop() if front else self._queue.popleft()
                    self._queued_bytes -= len(removed[1])
                    self.dropped += 1
        self._queue.appendleft(item) if front else self._queue.append(item)
        self._queued_bytes += size
        return True

    def _drop_stale_transients_locked(self) -> None:
        if self._pending_status is not None and self._pending_status[4] != self._conn_gen:
            self._pending_status = None
        if not self._queue:
            return
        kept: collections.deque[tuple[str, bytes, int, bool, bool, int, bool]] = collections.deque()
        kept_bytes = 0
        for item in self._queue:
            if not item[4] and item[5] != self._conn_gen:
                self.dropped += 1
            else:
                kept.append(item)
                kept_bytes += len(item[1])
        self._queue = kept
        self._queued_bytes = kept_bytes

    def _handle_connect(self, client: Any) -> None:
        conn_obj, client_gen = _capture_client_conn(client)
        if conn_obj is _UNCONNECTED:
            return
        use_tx_lock = conn_obj is None
        if use_tx_lock:
            self._tx_lock.acquire()
        try:
            with self._cond:
                self._conn_gen += 1
                self._conn_obj = conn_obj
                self._client_gen = client_gen
                self._connected = True
                self._drop_stale_transients_locked()
                self._cond.notify_all()
        finally:
            if use_tx_lock:
                self._tx_lock.release()
        if self._user_on_connect is not None:
            self._user_on_connect(client)

    def _send_now(
        self, topic: str, data: bytes, qos: int, retain: bool,
        expected_conn: Any = None, expected_client_gen: int = -1,
        *, is_goodbye: bool = False,
    ) -> bool:
        client = self._client
        if client is None:
            return False
        try:
            if expected_conn is not None:
                with client._lock:
                    if client._conn is not expected_conn or client._gen != expected_client_gen:
                        return False
                expected_conn.publish(topic, data, retain=retain, qos=qos)
                ok = True
            else:
                ok = bool(client.publish(topic, data, qos=qos, retain=retain))
        except Exception as exc:
            if expected_conn is not None:
                try:
                    if is_goodbye:
                        _abort_conn_only(client, expected_conn)
                    else:
                        client._drop(expected_conn)
                except Exception:
                    pass
            LOG.warning("mqtt publish %s raised: %s", topic, exc)
            return False
        if ok:
            with self._cond:
                self.published += 1
        return ok

    def _run_worker(self) -> None:
        while True:
            with self._cond:
                while (not self._connected or (not self._queue and self._pending_status is None)) and not self._stopped:
                    self._cond.wait(timeout=0.5)
                if self._stopped and (not self._connected or (not self._queue and self._pending_status is None)):
                    self._in_flight = False
                    self._cond.notify_all()
                    return
                if self._pending_status is not None and not self._closing:
                    ps = self._pending_status
                    self._pending_status = None
                    if ps[4] != self._conn_gen:
                        self._cond.notify_all()
                        continue
                    item = (ps[0], ps[1], ps[2], ps[3], False, ps[4], False)
                else:
                    if self._closing:
                        self._pending_status = None
                    item = self._queue.popleft()
                    self._queued_bytes -= len(item[1])
                if not item[4] and item[5] != self._conn_gen:
                    self.dropped += 1
                    self._cond.notify_all()
                    continue
                send_gen = self._conn_gen
                expected_conn = None if item[4] else self._conn_obj
                expected_client_gen = -1 if item[4] else self._client_gen
                self._in_flight = True
            if not item[4] and expected_conn is None:
                with self._tx_lock:
                    with self._cond:
                        if self._conn_gen != item[5] or not self._connected or self._conn_obj is not None:
                            self.dropped += 1
                            self._in_flight = False
                            self._cond.notify_all()
                            continue
                        send_gen = self._conn_gen
                    ok = self._send_now(item[0], item[1], item[2], item[3], is_goodbye=item[6])
            else:
                ok = self._send_now(item[0], item[1], item[2], item[3], expected_conn, expected_client_gen, is_goodbye=item[6])
            with self._cond:
                self._in_flight = False
                if ok:
                    if item[6]:
                        self._goodbye_sent = True
                    self._cond.notify_all()
                    continue
                if self._conn_gen == send_gen:
                    self._connected = False
                    self._conn_gen += 1
                self._drop_stale_transients_locked()
                if item[4]:
                    self._enqueue_locked(item, front=True)
                else:
                    self.dropped += 1
                self._cond.notify_all()
                if self._stopped:
                    return

    def publish(
        self, topic: str, payload: Any, *, qos: int = 0, retain: bool = False,
        queue_offline: bool = True, allow_closing: bool = False, is_goodbye: bool = False,
    ) -> bool:
        """Enqueue only; never blocks inference on socket I/O."""
        if self._client is None:
            return False
        data = bytes(payload) if isinstance(payload, (bytes, bytearray)) else json.dumps(payload, ensure_ascii=False).encode("utf-8")
        with self._cond:
            if self._closing and not allow_closing:
                return False
            if is_goodbye:
                self._expect_goodbye = True
            if not self._connected and not queue_offline:
                return False
            enqueued = self._enqueue_locked((topic, data, qos, retain, queue_offline, self._conn_gen, is_goodbye))
            if enqueued:
                self._cond.notify_all()
            return enqueued

    def publish_status_latest(self, topic: str, payload: Any, *, qos: int = 1, retain: bool = True) -> bool:
        """Coalesced single-slot online status: never evicted by transients and never evicts durable items."""
        if self._client is None:
            return False
        data = bytes(payload) if isinstance(payload, (bytes, bytearray)) else json.dumps(payload, ensure_ascii=False).encode("utf-8")
        with self._cond:
            if self._closing or not self._connected:
                return False
            self._pending_status = (topic, data, qos, retain, self._conn_gen)
            self._cond.notify_all()
            return True

    def flush(self, timeout: float = 1.0) -> bool:
        deadline = time.monotonic() + timeout
        with self._cond:
            while (self._queue or self._pending_status is not None or self._in_flight) and (self._connected or self._in_flight):
                rem = deadline - time.monotonic()
                if rem <= 0:
                    return False
                self._cond.wait(timeout=rem)
            return not self._queue and self._pending_status is None and not self._in_flight

    def mark_closing(self) -> None:
        with self._cond:
            self._closing = True
            self._pending_status = None

    @property
    def closing(self) -> bool:
        with self._cond:
            return self._closing

    def disconnect(self, timeout: float = 1.0) -> None:
        deadline = time.monotonic() + max(0.0, timeout)
        with self._cond:
            self._closing = True
            self._stopped = True
            self._pending_status = None
            self._cond.notify_all()
            worker = self._worker
        if worker is not None and worker is not threading.current_thread():
            worker.join(timeout=timeout)
        with self._cond:
            skip_graceful = (self._has_will or self._expect_goodbye) and not self._goodbye_sent
        if self._client is None:
            return
        if skip_graceful:
            _abort_mqtt_client(self._client, timeout=max(0.2, deadline - time.monotonic()))
            return
        try:
            self._client.disconnect()
        except Exception:
            pass
