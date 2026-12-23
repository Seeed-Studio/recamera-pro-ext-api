"""esk_hub_v1 output profile (sensecraft.detection/1 + status/LWT + snapshot + control)."""
from __future__ import annotations

import collections, hashlib, json, logging, math, threading, time
from typing import Any, Callable, Mapping

from config_checks import is_valid_event_id
from preview_server import SNAPSHOT_MAX_BYTES, FrameStore

from .base import BoundedMqttPublisher, FrameContext, OutputProfile, now_ms

LOG = logging.getLogger("vision-generic.esk_hub")
DETECTION_SCHEMA, STATUS_SCHEMA = "sensecraft.detection/1", "sensecraft.status/1"
COMMAND_SCHEMA, ACK_SCHEMA = "sensecraft.command/1", "sensecraft.ack/1"
MAX_CONTROL_BYTES = 4096
MAX_ACK_CACHE_ENTRIES, MAX_ACK_CACHE_BYTES = 1024, 256 * 1024


class EskHubV1Profile(OutputProfile):
    """Converged edge-security-kit hub-mode adapter backed by libvb_algo_c tracks.

    Bounded in-memory control deduplication retains up to 1024 compact SHA-256
    command entries (256 KiB cap) per session; unbounded cross-eviction replay
    tracking is intentionally omitted to keep memory bounded and avoid sender
    wall-clock poisoning.
    """

    name = "esk_hub_v1"

    def __init__(
        self,
        *,
        vb_config: Mapping[str, Any],
        frame_store: FrameStore | None = None,
        health_fn: Callable[[], dict[str, Any]] | None = None,
        fps_fn: Callable[[], float] | None = None,
        stream_state_fn: Callable[[], str] | None = None,
        on_set_conf: Callable[[str, float], bool] | None = None,
        model_id: str = "unknown",
        app_version: str = "0.1.0",
        client_factory=None,
        **_: Any,
    ) -> None:
        self.device_id = str(vb_config["device_id"])
        self.stream_id = str(vb_config["streams"][0]["stream_id"])
        mqtt, opts = vb_config["mqtt"], (vb_config["app"].get("options") or {})
        out_opts = opts.get("output") or {}
        self.labels = {str(k): str(v) for k, v in (opts.get("labels") or {}).items()}
        self.status_interval_s = float(mqtt.get("status_interval_s", 30.0))
        self.app_version, self.model_id, self.frame_store = app_version, model_id, frame_store
        self.health_fn = health_fn or (lambda: {"fps": 0.0, "decode": "sw", "backend": "rknn", "fallback_active": False})
        self.fps_fn, self.stream_state_fn = fps_fn or (lambda: 0.0), stream_state_fn or (lambda: "running")
        self.on_set_conf = on_set_conf
        self.session_id, self.started_at = str(now_ms()), time.monotonic()
        self._last_status, self._status_lock = float("-inf"), threading.Lock()
        self._ack_cache: collections.OrderedDict[bytes, tuple[dict[str, Any], int]] = collections.OrderedDict()
        self._ack_bytes = 0
        self.snapshot_count = 0

        adv_host = str(out_opts.get("preview_advertise_host", "") or "").strip()
        if adv_host and ":" in adv_host and not adv_host.startswith("["):
            adv_host = f"[{adv_host}]"
        p_port = int(out_opts.get("preview_port", 0) or 0)
        base_url = f"http://{adv_host}:{p_port}" if (adv_host and p_port > 0) else ""
        self.preview_url = f"{base_url}/preview/{self.stream_id}.jpg" if base_url else ""
        self.live_url = f"{base_url}/live/{self.stream_id}" if base_url else ""

        base = str(mqtt["topic_root"]).rstrip("/")
        self.topic_detections = f"{base}/detections/{self.stream_id}"
        self.topic_status, self.topic_snapshot = f"{base}/status", f"{base}/snapshot"
        self.topic_cmd_snapshot, self.topic_cmd_control = f"{base}/cmd/snapshot", f"{base}/cmd/control"
        self.topic_ack = f"{base}/cmd/ack"
        will = json.dumps({
            "schema": STATUS_SCHEMA, "timestamp": now_ms(), "session_id": self.session_id,
            "device_id": self.device_id, "online": False,
        }).encode("utf-8")
        self.mqtt = BoundedMqttPublisher(
            host=str(mqtt.get("host", "")), port=int(mqtt.get("port", 1883)),
            username=str(mqtt.get("username", "")), password=str(mqtt.get("password", "")),
            client_id=f"esk-{self.device_id}-{self.session_id}",
            keepalive=int(mqtt.get("keepalive_s", 30)),
            will_topic=self.topic_status, will_payload=will, will_qos=1, will_retain=True,
            on_connect=lambda _c: self.publish_status(online=True), on_message=self._on_message,
            subscriptions=((self.topic_cmd_snapshot, 1), (self.topic_cmd_control, 1)),
            client_factory=client_factory,
        )

    def connect(self) -> None:
        self.mqtt.connect()

    def _on_message(self, topic: str, payload: bytes) -> None:
        if len(payload) > MAX_CONTROL_BYTES:
            LOG.warning("dropping oversized message on %s (%d bytes)", topic, len(payload))
            return
        try:
            req = json.loads(payload.decode("utf-8"))
        except (UnicodeDecodeError, ValueError) as exc:
            LOG.warning("bad message on %s: %s", topic, exc)
            return
        if isinstance(req, dict):
            if topic == self.topic_cmd_snapshot:
                self._handle_snapshot(req)
            elif topic == self.topic_cmd_control:
                self._handle_control(req)

    def _handle_snapshot(self, req: dict[str, Any]) -> bool:
        event_id, sid = req.get("event_id"), req.get("stream_id")
        if not is_valid_event_id(event_id) or (sid and sid != self.stream_id) or self.frame_store is None:
            return False
        jpeg = self.frame_store.get_jpeg(SNAPSHOT_MAX_BYTES)
        if jpeg is None:
            return False
        if not self.mqtt.publish(f"{self.topic_snapshot}/{event_id}", jpeg, qos=1, retain=False, queue_offline=False):
            return False
        self.snapshot_count += 1
        return True

    def _store_ack(self, key: bytes, outcome: dict[str, Any]) -> None:
        size = len(key) + len(json.dumps(outcome, separators=(",", ":")).encode("utf-8"))
        if size > MAX_ACK_CACHE_BYTES:
            return
        while self._ack_cache and (len(self._ack_cache) >= MAX_ACK_CACHE_ENTRIES or self._ack_bytes + size > MAX_ACK_CACHE_BYTES):
            _k, (_old_out, old_sz) = self._ack_cache.popitem(last=False)
            self._ack_bytes -= old_sz
        self._ack_cache[key] = (outcome, size)
        self._ack_bytes += size

    def _materialize_ack(self, req_id: str, outcome: dict[str, Any]) -> dict[str, Any]:
        return {
            "schema": ACK_SCHEMA, "session_id": self.session_id,
            "device_id": self.device_id, "request_id": req_id, **outcome,
        }

    def _handle_control(self, req: dict[str, Any]) -> dict[str, Any] | None:
        if req.get("schema") != COMMAND_SCHEMA or req.get("device_id") != self.device_id:
            return None
        ts = req.get("timestamp")
        req_id, cmd, params = req.get("request_id"), req.get("command"), req.get("params")
        if (isinstance(ts, bool) or not isinstance(ts, int) or ts < 0
                or not isinstance(req_id, str) or not req_id
                or not isinstance(cmd, str) or not isinstance(params, dict)):
            return None
        if cmd not in ("add_stream", "remove_stream", "set_conf_threshold"):
            LOG.warning("ignoring unsupported control command %r (request_id=%r)", cmd, req_id)
            return None
        cache_key = hashlib.sha256(req_id.encode("utf-8")).digest()
        if cache_key in self._ack_cache:
            ack = self._materialize_ack(req_id, self._ack_cache[cache_key][0])
            self.mqtt.publish(self.topic_ack, ack, qos=1, retain=False)
            return ack
        ok, error, applied = False, "", {}
        if cmd in ("add_stream", "remove_stream"):
            error = "single-stream device"
        elif cmd == "set_conf_threshold":
            sid, thr = params.get("stream_id"), params.get("conf_threshold")
            if sid != self.stream_id:
                error = "unknown stream_id"
            else:
                try:
                    thr_f = None if isinstance(thr, bool) or not isinstance(thr, (int, float)) else float(thr)
                except (OverflowError, TypeError, ValueError):
                    thr_f = None
                if thr_f is None or not math.isfinite(thr_f) or not (0.0 <= thr_f <= 1.0):
                    error = "conf_threshold must be a finite number in [0, 1]"
                elif self.on_set_conf is None or not self.on_set_conf(self.stream_id, thr_f):
                    error = "failed to apply conf_threshold"
                else:
                    ok, applied = True, {"stream_id": self.stream_id, "conf_threshold": thr_f, "persisted": False}
        outcome: dict[str, Any] = {"timestamp": now_ms(), "command": cmd, "ok": ok}
        outcome["applied" if ok else "error"] = applied if ok else error
        self._store_ack(cache_key, outcome)
        ack = self._materialize_ack(req_id, outcome)
        self.mqtt.publish(self.topic_ack, ack, qos=1, retain=False)
        return ack

    def status_payload(self, online: bool = True) -> dict[str, Any]:
        payload: dict[str, Any] = {
            "schema": STATUS_SCHEMA, "timestamp": now_ms(), "session_id": self.session_id,
            "device_id": self.device_id, "online": online,
        }
        if online:
            health = self.health_fn()
            state = self.stream_state_fn()
            stream: dict[str, Any] = {
                "stream_id": self.stream_id, "state": state if state in ("running", "reconnecting", "stopped") else "reconnecting",
                "fps": round(float(self.fps_fn()), 2), "decode": health.get("decode", "sw"),
            }
            if self.preview_url:
                stream["preview_url"] = self.preview_url
            if self.live_url:
                stream["live_url"] = self.live_url
            payload.update({
                "streams": [stream], "health": health,
                "versions": {"app": self.app_version, "model": self.model_id},
                "uptime_s": round(time.monotonic() - self.started_at, 1),
            })
        return payload

    def _publish_status_locked(self, online: bool = True) -> dict[str, Any]:
        if online and self.mqtt.closing:
            return self.status_payload(online=False)
        payload = self.status_payload(online=online)
        # Coalesced single-slot online status never evicts durables or gets evicted by transients.
        ok = (self.mqtt.publish_status_latest(self.topic_status, payload, qos=1, retain=True)
              if online else self.mqtt.publish(self.topic_status, payload, qos=1, retain=True, queue_offline=False))
        self._last_status = time.monotonic() if (ok or not online) else float("-inf")
        return payload

    def publish_status(self, online: bool = True) -> dict[str, Any]:
        with self._status_lock:
            return self._publish_status_locked(online=online)

    def publish_status_if_due(self) -> None:
        if not self.mqtt.enabled:
            return
        with self._status_lock:
            if (time.monotonic() - self._last_status) >= self.status_interval_s:
                self._publish_status_locked(online=True)

    def build_detection_payload(self, ctx: FrameContext) -> dict[str, Any]:
        items = [
            {
                "track_id": int(tr["track_id"]),
                "class": self.labels.get(str(tr["class_id"]), str(tr["class_id"])),
                "score": round(max(0.0, min(1.0, float(tr["score"]))), 4),
                "bbox": [round(max(0.0, min(1.0, float(v))), 6) for v in tr["frame_norm"]],
            }
            for tr in ctx.tracks if int(tr.get("track_id", 0)) >= 1 and int(tr.get("misses", 0)) == 0
        ]
        return {
            "schema": DETECTION_SCHEMA, "timestamp": max(0, int(ctx.wall_ms)),
            "session_id": self.session_id, "frame_id": int(ctx.frame_id),
            "device_id": self.device_id, "stream_id": self.stream_id,
            "coordinate_space": "frame_norm",
            "frame": {"w": max(1, int(ctx.src_w)), "h": max(1, int(ctx.src_h))},
            "inference_time_ms": round(max(0.0, float(ctx.inference_ms)), 3),
            "pipeline_ms": round(max(0.0, float(ctx.pipeline_ms)), 3),
            "detections": items, "health": dict(ctx.health),
        }

    def emit_frame(self, ctx: FrameContext) -> list[tuple[str, dict[str, Any]]]:
        payload = self.build_detection_payload(ctx)
        self.mqtt.publish(self.topic_detections, payload, qos=0, retain=False, queue_offline=False)
        return [(self.topic_detections, payload)]

    def on_config_reload(self, vb_config: dict[str, Any]) -> None:
        self.labels = {str(k): str(v) for k, v in ((vb_config["app"].get("options") or {}).get("labels") or {}).items()}

    def shutdown(self) -> None:
        with self._status_lock:
            self.mqtt.mark_closing()
            self.mqtt.publish(
                self.topic_status, self.status_payload(online=False),
                qos=1, retain=True, queue_offline=False, allow_closing=True, is_goodbye=True,
            )
        self.mqtt.disconnect(timeout=1.0)
