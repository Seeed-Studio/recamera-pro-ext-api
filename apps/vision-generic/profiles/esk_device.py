"""esk_device_v1 output profile (standalone edge rules -> sensecraft.event/1)."""
from __future__ import annotations

import collections
import json
import math
import threading
import time
from typing import Any, Callable, Mapping

from preview_server import SNAPSHOT_MAX_BYTES, FrameStore

from .base import BoundedMqttPublisher, FrameContext, OutputProfile, now_ms

EVENT_SCHEMA = "sensecraft.event/1"
STATUS_SCHEMA = "sensecraft.status/1"

_EVENT_MAP = {
    "zone_enter": ("zone_enter", "zone_id"),
    "zone_dwell": ("loitering", "zone_id"),
    "dwell_start": ("loitering", "zone_id"),
    "dwell_update": ("loitering", "zone_id"),
    "line_cross": ("line_cross", "line_id"),
}


class _CentroidLineCross:
    """ESK MQTT.md / HUB_SPEC §2.1 centroid line_cross adapter (retail-vision@7e773a05 uses bottom-center)."""

    def __init__(self, analyzers: list[dict[str, Any]]) -> None:
        self._rules: list[dict[str, Any]] = []
        self._state: dict[tuple[int, int], dict[str, Any]] = {}
        self._lost: list[collections.deque[tuple[float, float, float, float, tuple[float, float], int, int]]] = []
        for an in analyzers:
            if an.get("name") != "line_cross":
                continue
            cfg = an.get("config") or {}
            classes = set(cfg.get("classes") or ())
            band = max(0.0, float(cfg.get("band", 0.0)))
            min_travel = max(0.0, float(cfg.get("min_travel", 0.02)))
            min_track_frames = max(0, int(cfg.get("min_track_frames", 3)))
            reborn_window_s = max(0.0, float(cfg.get("reborn_window_s", 1.5)))
            reborn_dist = max(0.0, float(cfg.get("reborn_dist", 0.05)))
            chain_gap_s = float(cfg.get("line_chain_gap_ms", 1000.0)) / 1000.0
            for ln in cfg.get("lines") or ():
                ax, ay = float(ln["a"][0]), float(ln["a"][1])
                bx, by = float(ln["b"][0]), float(ln["b"][1])
                seg_len = math.hypot(bx - ax, by - ay)
                if seg_len > 1e-9:
                    self._rules.append({
                        "id": str(ln["id"]), "a": (ax, ay), "b": (bx, by),
                        "len": seg_len, "band": band, "classes": classes,
                        "min_travel": min_travel, "min_track_frames": min_track_frames,
                        "reborn_window_s": reborn_window_s, "reborn_dist": reborn_dist,
                        "chain_gap_s": chain_gap_s,
                    })
                    self._lost.append(collections.deque())

    @property
    def active(self) -> bool:
        return bool(self._rules)

    def _prune_lost(self, ri: int, t_mono_s: float) -> None:
        dq, win = self._lost[ri], self._rules[ri]["reborn_window_s"]
        while dq and (t_mono_s - dq[0][0]) > win:
            dq.popleft()

    def _handle_removed(self, removed: list[int], t_mono_s: float) -> None:
        if not removed:
            return
        gone = {int(t) for t in removed}
        for key in [k for k in self._state if k[1] in gone]:
            ri, _tid = key
            st = self._state.pop(key)
            if st["counted"] != 0:
                lx, ly = st["last_pt"]
                self._lost[ri].append((t_mono_s, st["last_seen_s"], lx, ly, st["pt"], st["counted"], st["side"]))
            self._prune_lost(ri, t_mono_s)

    def _eval_rule(self, ri: int, r: dict[str, Any], tid: int, px: float, py: float, cid: int, score: float, t_mono_s: float) -> dict[str, Any] | None:
        key = (ri, tid)
        st = self._state.get(key)
        if st is not None and (t_mono_s - st["last_seen_s"]) > r["chain_gap_s"]:
            st = None
            self._state.pop(key, None)
        if st is None:
            self._prune_lost(ri, t_mono_s)
            counted, side, seed_pt, seed_ts = 0, 0, (px, py), t_mono_s
            dq = self._lost[ri]
            for idx, (lt, obs_t, lx, ly, spt, lc, ls) in enumerate(dq):
                if (t_mono_s - lt) <= r["reborn_window_s"] and math.hypot(px - lx, py - ly) <= r["reborn_dist"]:
                    counted = lc
                    # Only inherit geometric side when the real observation chain has not expired.
                    if (t_mono_s - obs_t) <= r["chain_gap_s"]:
                        side, seed_pt, seed_ts = ls, spt, obs_t
                    del dq[idx]
                    break
            st = {"side": side, "pt": seed_pt, "last_seen_s": seed_ts, "last_pt": (px, py), "age": 0, "counted": counted, "anchor": None}
            self._state[key] = st
        st["age"] += 1
        st["last_seen_s"] = t_mono_s
        st["last_pt"] = (px, py)
        (ax, ay), (bx, by) = r["a"], r["b"]
        dx, dy = bx - ax, by - ay
        cross = dx * (py - ay) - dy * (px - ax)
        if cross == 0.0 or (r["band"] > 0.0 and abs(cross) / r["len"] <= r["band"]):
            return None
        cur = 1 if cross > 0.0 else -1
        prev_side, (p1x, p1y) = st["side"], st["pt"]
        st["side"], st["pt"] = cur, (px, py)
        if prev_side == 0 or prev_side == cur:
            return None
        if st["age"] < r["min_track_frames"]:
            return None
        ux, uy = px - p1x, py - p1y
        denom = ux * dy - uy * dx
        if denom == 0.0:
            return None
        t = ((ax - p1x) * uy - (ay - p1y) * ux) / denom
        if not (0.0 <= t <= 1.0):
            return None
        direction_i = 1 if prev_side > 0 else -1
        if st["counted"] == direction_i:
            return None
        if st["anchor"] is not None and math.hypot(px - st["anchor"][0], py - st["anchor"][1]) < r["min_travel"]:
            return None
        st["counted"], st["anchor"] = direction_i, (px, py)
        return {
            "type": "line_cross", "track_id": tid,
            "fields": {
                "line_id": r["id"], "direction": "forward" if direction_i > 0 else "backward",
                "class_id": cid, "score": score,
            },
        }

    def step(self, tracks: list[dict[str, Any]], removed: list[int], t_mono_s: float) -> list[dict[str, Any]]:
        self._handle_removed(removed, t_mono_s)
        events: list[dict[str, Any]] = []
        for tr in tracks:
            tid = int(tr.get("track_id", 0))
            if tid < 1:
                continue
            if int(tr.get("misses", 0)) != 0:
                # Match native line_cross.cpp track-age counting without feeding coasted centroids.
                for ri in range(len(self._rules)):
                    st = self._state.get((ri, tid))
                    if st is not None:
                        st["age"] += 1
                continue
            px, py = float(tr["frame_norm"][0]), float(tr["frame_norm"][1])
            cid, score = int(tr.get("class_id", 0)), float(tr.get("score", 0.0))
            for ri, r in enumerate(self._rules):
                if r["classes"] and cid not in r["classes"]:
                    continue
                ev = self._eval_rule(ri, r, tid, px, py, cid, score, t_mono_s)
                if ev is not None:
                    events.append(ev)
        return events


def _lc_signature(vb_config: Mapping[str, Any]) -> str:
    analyzers = [a for a in ((vb_config["streams"][0].get("options") or {}).get("analyzers") or []) if a.get("name") == "line_cross"]
    return json.dumps({"analyzers": analyzers, "tracker": vb_config.get("tracker") or {}}, sort_keys=True, separators=(",", ":"))


class EskDeviceV1Profile(OutputProfile):
    """Emits device-originated sensecraft.event/1 from libvb_algo_c analyzer events."""

    name = "esk_device_v1"

    def __init__(
        self,
        *,
        vb_config: Mapping[str, Any],
        frame_store: FrameStore | None = None,
        health_fn: Callable[[], dict[str, Any]] | None = None,
        fps_fn: Callable[[], float] | None = None,
        stream_state_fn: Callable[[], str] | None = None,
        client_factory=None,
        **_: Any,
    ) -> None:
        self.device_id = str(vb_config["device_id"])
        self.stream_id = str(vb_config["streams"][0]["stream_id"])
        self.frame_store = frame_store
        mqtt = vb_config["mqtt"]
        opts = vb_config["app"].get("options") or {}
        self.labels = {str(k): str(v) for k, v in (opts.get("labels") or {"0": "person"}).items()}
        self.status_interval_s = float(mqtt.get("status_interval_s", 30.0))
        self.health_fn = health_fn or (lambda: {"fps": 0.0, "decode": "sw", "backend": "rknn", "fallback_active": False})
        self.fps_fn = fps_fn or (lambda: 0.0)
        self.stream_state_fn = stream_state_fn or (lambda: "running")

        self.session_id = str(now_ms())
        self._event_seq = 0
        self._last_status = float("-inf")
        self._status_lock = threading.Lock()
        self._centroid_lc = _CentroidLineCross((vb_config["streams"][0].get("options") or {}).get("analyzers") or [])
        self._centroid_lc_sig = _lc_signature(vb_config)

        base = str(mqtt["topic_root"]).rstrip("/")
        self.topic_events = f"{base}/events/{self.stream_id}"
        self.topic_status = f"{base}/status"
        self.topic_snapshot = f"{base}/snapshot"
        will = json.dumps({
            "schema": STATUS_SCHEMA,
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
            client_id=f"esk-dev-{self.device_id}-{self.session_id}",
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
            "schema": STATUS_SCHEMA,
            "timestamp": now_ms(),
            "session_id": self.session_id,
            "device_id": self.device_id,
            "online": online,
        }
        if online:
            state = self.stream_state_fn()
            payload["streams"] = [{
                "stream_id": self.stream_id,
                "state": state if state in ("running", "reconnecting", "stopped") else "reconnecting",
                "fps": round(float(self.fps_fn()), 2),
                "decode": self.health_fn().get("decode", "sw"),
            }]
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
        track_by_id = {int(t["track_id"]): t for t in ctx.tracks}
        raw_events = (
            [e for e in ctx.events if str(e.get("type", "")) != "line_cross"] + self._centroid_lc.step(ctx.tracks, ctx.removed, ctx.t_mono_s)
            if self._centroid_lc.active else ctx.events
        )
        emitted: list[tuple[str, dict[str, Any]]] = []
        event_ids: list[str] = []
        for ev in raw_events:
            mapping = _EVENT_MAP.get(str(ev.get("type", "")))
            if mapping is None:
                continue
            event_type, rule_key = mapping
            fields = ev.get("fields") or {}
            tid = max(0, int(ev.get("track_id", 0)))
            tr = track_by_id.get(tid)
            bbox = (
                [round(max(0.0, min(1.0, float(v))), 6) for v in tr["frame_norm"]]
                if tr is not None
                else [0.5, 0.5, 0.0, 0.0]
            )
            self._event_seq += 1
            event_id = f"{self.device_id}-{self.session_id}-{self._event_seq}"
            payload: dict[str, Any] = {
                "schema": EVENT_SCHEMA,
                "origin": "device",
                "timestamp": max(0, int(ctx.wall_ms)),
                "session_id": self.session_id,
                "event_id": event_id,
                "device_id": self.device_id,
                "stream_id": self.stream_id,
                "event_type": event_type,
                "rule_name": str(fields.get(rule_key) or event_type),
                "track_id": tid,
                "bbox": bbox,
            }
            if event_type == "line_cross":
                direction = str(fields.get("direction", "forward"))
                if direction not in ("forward", "backward"):
                    continue
                payload["direction"] = direction
            if event_type == "loitering":
                payload["dwell_s"] = max(0.0, float(fields.get("dwell_s", 0.0)))
            if "score" in fields:
                payload["score"] = max(0.0, min(1.0, float(fields["score"])))
            if "class_id" in fields:
                cid = str(fields["class_id"])
                payload["class"] = self.labels.get(cid, cid)
            self.mqtt.publish(self.topic_events, payload, qos=1, retain=False)
            emitted.append((self.topic_events, payload))
            event_ids.append(event_id)
        if event_ids and self.frame_store is not None:
            jpeg = self.frame_store.get_jpeg(SNAPSHOT_MAX_BYTES)
            if jpeg is not None:
                for eid in event_ids:
                    self.mqtt.publish(f"{self.topic_snapshot}/{eid}", jpeg, qos=1, retain=False, queue_offline=False)
        return emitted

    def on_config_reload(self, vb_config: dict[str, Any]) -> None:
        opts = vb_config["app"].get("options") or {}
        self.labels = {str(k): str(v) for k, v in (opts.get("labels") or {}).items()}
        new_sig = _lc_signature(vb_config)
        if new_sig != self._centroid_lc_sig:
            self._centroid_lc = _CentroidLineCross((vb_config["streams"][0].get("options") or {}).get("analyzers") or [])
            self._centroid_lc_sig = new_sig

    def shutdown(self) -> None:
        with self._status_lock:
            self.mqtt.mark_closing()
            self.mqtt.publish(
                self.topic_status, self._status_payload(False),
                qos=1, retain=True, queue_offline=False, allow_closing=True, is_goodbye=True,
            )
        self.mqtt.disconnect(timeout=1.0)
