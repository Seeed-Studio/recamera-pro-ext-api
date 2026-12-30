"""fire_smoke_v1 output profile (emits fire_smoke.alert/1 batches at publish_hz)."""
from __future__ import annotations

from typing import Any, Mapping

from .base import BoundedMqttPublisher, FrameContext, OutputProfile

SCHEMA = "fire_smoke.alert/1"
VALID_LABELS = frozenset(("fire", "smoke"))
MAX_BATCH_DETS = 64


def _bbox_norm_to_payload(fn: list[float], frame_w: int, frame_h: int) -> tuple[float, float, dict[str, float]]:
    cx, cy, w, h = fn
    cx_pct = round(max(0.0, min(100.0, cx * 100.0)), 2)
    cy_pct = round(max(0.0, min(100.0, cy * 100.0)), 2)
    x1 = max(0.0, (cx - w * 0.5) * frame_w)
    y1 = max(0.0, (cy - h * 0.5) * frame_h)
    return cx_pct, cy_pct, {
        "x": round(x1, 1), "y": round(y1, 1),
        "w": round(max(0.0, w * frame_w), 1), "h": round(max(0.0, h * frame_h), 1),
    }


class FireSmokeV1Profile(OutputProfile):
    """Rate-limited 1 Hz fire_smoke.alert/1 adapter over libvb_algo_c temporal_debounce."""

    name = "fire_smoke_v1"

    def __init__(self, *, vb_config: Mapping[str, Any], client_factory=None, **_: Any) -> None:
        self.device_id = str(vb_config["device_id"])
        self.stream_id = str(vb_config["streams"][0]["stream_id"])
        mqtt = vb_config["mqtt"]
        opts = vb_config["app"].get("options") or {}
        out_opts = opts.get("output") or {}
        self.labels = {str(k): str(v) for k, v in (opts.get("labels") or {"0": "smoke", "1": "fire"}).items()}
        self.min_interval_s = 1.0 / max(0.1, float(out_opts.get("publish_hz", 1.0)))
        self._last_pub_s = -1e9
        self.topic = f"{str(mqtt['topic_root']).rstrip('/')}/{self.stream_id}"
        self.mqtt = BoundedMqttPublisher(
            host=str(mqtt.get("host", "")), port=int(mqtt.get("port", 1883)),
            username=str(mqtt.get("username", "")), password=str(mqtt.get("password", "")),
            client_id=f"fire-smoke-{self.device_id}", keepalive=int(mqtt.get("keepalive_s", 30)),
            client_factory=client_factory,
        )

    def connect(self) -> None:
        self.mqtt.connect()

    def build_payload(self, ctx: FrameContext) -> dict[str, Any]:
        candidates = []
        for det in ctx.detections:
            cid = int(det["class_id"])
            label = str(det.get("label") or self.labels.get(str(cid), ""))
            if label in VALID_LABELS:
                candidates.append((max(0.0, min(1.0, float(det["score"]))), cid, label, det["frame_norm"]))
        candidates.sort(key=lambda item: item[0], reverse=True)
        valid_items: list[dict[str, Any]] = []
        fire_n = smoke_n = 0
        max_conf = 0.0
        for slot, (conf, cid, label, fn) in enumerate(candidates[:MAX_BATCH_DETS]):
            cx_pct, cy_pct, bbox = _bbox_norm_to_payload(fn, ctx.src_w, ctx.src_h)
            valid_items.append({
                "slot": slot, "label": label, "class_id": cid, "confidence": round(conf, 4),
                "cx_pct": cx_pct, "cy_pct": cy_pct, "bbox": bbox,
            })
            fire_n += label == "fire"
            smoke_n += label == "smoke"
            max_conf = max(max_conf, conf)
        deb = ctx.states.get("temporal_debounce") or {}
        return {
            "schema": SCHEMA, "device_id": self.device_id, "stream_id": self.stream_id,
            "timestamp": max(0, int(ctx.wall_ms)),
            "frame_width": max(1, int(ctx.src_w)), "frame_height": max(1, int(ctx.src_h)),
            "alarm": {
                "active": bool(deb.get("active", False)), "fire_count": fire_n,
                "smoke_count": smoke_n, "max_confidence": round(max_conf, 4),
                "consecutive_hits": max(0, int(deb.get("consecutive_hits", 0))),
            },
            "detections": valid_items,
        }

    def emit_frame(self, ctx: FrameContext) -> list[tuple[str, dict[str, Any]]]:
        if (ctx.t_mono_s - self._last_pub_s) < self.min_interval_s:
            return []
        self._last_pub_s = ctx.t_mono_s
        payload = self.build_payload(ctx)
        self.mqtt.publish(self.topic, payload, qos=1, retain=False)
        return [(self.topic, payload)]

    def on_config_reload(self, vb_config: dict[str, Any]) -> None:
        opts = vb_config["app"].get("options") or {}
        out_opts = opts.get("output") or {}
        self.min_interval_s = 1.0 / max(0.1, float(out_opts.get("publish_hz", 1.0)))
        self.labels = {str(k): str(v) for k, v in (opts.get("labels") or {}).items()}

    def shutdown(self) -> None:
        self.mqtt.mark_closing()
        self.mqtt.disconnect()
