"""vb_default output profile (vb.event/1 + vb.frame/1 + vb.status/1 with LWT)."""
from __future__ import annotations

import json
import threading
import time
from typing import Any, Callable, Mapping

from .base import BoundedMqttPublisher, FrameContext, OutputProfile, now_ms


class VbDefaultProfile(OutputProfile):
    """Standard vision-base MQTT profile for arbitrary analyzer combinations."""

    name = "vb_default"

    def __init__(
        self,
        *,
        vb_config: Mapping[str, Any],
        health_fn: Callable[[], dict[str, Any]] | None = None,
        client_factory=None,
        **_: Any,
    ) -> None:
        self.device_id = str(vb_config["device_id"])
        self.stream_id = str(vb_config["streams"][0]["stream_id"])
        mqtt = vb_config["mqtt"]
        opts = vb_config["app"].get("options") or {}
        out_opts = opts.get("output") or {}
        self.labels = {str(k): str(v) for k, v in (opts.get("labels") or {}).items()}
        self.status_interval_s = float(mqtt.get("status_interval_s", 30.0))
        self.frame_interval_s = 1.0 / max(0.1, float(out_opts.get("publish_hz", 1.0)))
        self.health_fn = health_fn or (lambda: {})
        self._last_status = float("-inf")
        self._last_frame = -1e9
        self._status_lock = threading.Lock()
        self.session_id = str(now_ms())

        base = str(mqtt["topic_root"]).rstrip("/")
        self.topic_frame = f"{base}/frame/{self.stream_id}"
        self.topic_event = f"{base}/event/{self.stream_id}"
        self.topic_status = f"{base}/status"
        will = json.dumps({
            "schema": "vb.status/1",
            "timestamp": now_ms(),
            "session_id": self.session_id,
            "device_id": self.device_id,
            "online": False,
        }).encode("utf-8")
        self.mqtt = BoundedMqttPublisher(
            host=str(mqtt.get("host", "")),
            port=int(mqtt.get("port", 1883)),
            username=str(mqtt.get("username", "")),
            password=str(mqtt.get("password", "")),
            client_id=f"vb-{self.device_id}-{self.session_id}",
            keepalive=int(mqtt.get("keepalive_s", 30)),
            will_topic=self.topic_status,
            will_payload=will,
            will_qos=1,
            will_retain=True,
            on_connect=lambda _c: self.publish_status(online=True),
            client_factory=client_factory,
        )

    def connect(self) -> None:
        self.mqtt.connect()

    def _status_payload(self, online: bool) -> dict[str, Any]:
        payload: dict[str, Any] = {
            "schema": "vb.status/1",
            "timestamp": now_ms(),
            "session_id": self.session_id,
            "device_id": self.device_id,
            "online": online,
        }
        if online:
            payload["health"] = self.health_fn()
            payload["stream_id"] = self.stream_id
        return payload

    def _publish_status_locked(self, online: bool = True) -> dict[str, Any]:
        if online and self.mqtt.closing:
            return self._status_payload(False)
        payload = self._status_payload(online)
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

    def emit_frame(self, ctx: FrameContext) -> list[tuple[str, dict[str, Any]]]:
        emitted: list[tuple[str, dict[str, Any]]] = []
        for ev in ctx.events:
            msg = {
                "schema": "vb.event/1",
                "timestamp": max(0, int(ctx.wall_ms)),
                "session_id": self.session_id,
                "device_id": self.device_id,
                "stream_id": self.stream_id,
                "seq": int(ctx.frame_id),
                "analyzer": ev.get("analyzer", ""),
                "type": ev.get("type", ""),
                "track_id": int(ev.get("track_id", 0)),
                "fields": ev.get("fields", {}),
            }
            self.mqtt.publish(self.topic_event, msg, qos=1, retain=False)
            emitted.append((self.topic_event, msg))
        if (ctx.t_mono_s - self._last_frame) >= self.frame_interval_s:
            self._last_frame = ctx.t_mono_s
            frame_msg = {
                "schema": "vb.frame/1",
                "timestamp": max(0, int(ctx.wall_ms)),
                "session_id": self.session_id,
                "device_id": self.device_id,
                "stream_id": self.stream_id,
                "seq": int(ctx.frame_id),
                "frame": {"w": int(ctx.src_w), "h": int(ctx.src_h)},
                "detections": [
                    {
                        "class_id": int(d["class_id"]),
                        "label": self.labels.get(str(d["class_id"]), str(d["class_id"])),
                        "score": round(float(d["score"]), 4),
                        "bbox": [round(float(v), 6) for v in d["frame_norm"]],
                    }
                    for d in ctx.detections
                ],
                "states": ctx.states,
            }
            self.mqtt.publish(self.topic_frame, frame_msg, qos=0, retain=False, queue_offline=False)
            emitted.append((self.topic_frame, frame_msg))
        return emitted

    def on_config_reload(self, vb_config: dict[str, Any]) -> None:
        opts = vb_config["app"].get("options") or {}
        out_opts = opts.get("output") or {}
        self.frame_interval_s = 1.0 / max(0.1, float(out_opts.get("publish_hz", 1.0)))
        self.labels = {str(k): str(v) for k, v in (opts.get("labels") or {}).items()}

    def shutdown(self) -> None:
        with self._status_lock:
            self.mqtt.mark_closing()
            self.mqtt.publish(
                self.topic_status, self._status_payload(False),
                qos=1, retain=True, queue_offline=False, allow_closing=True, is_goodbye=True,
            )
        self.mqtt.disconnect(timeout=1.0)
