"""Parking output profiles aligned with edge-parking-vision contracts (crossing/occupancy/slots)."""
from __future__ import annotations

import datetime
import json
import math
import os
import threading
import time
import uuid
from pathlib import Path
from typing import Any, Callable, Mapping

from config_checks import VEHICLE_CLASS_MAP

from .base import BoundedMqttPublisher, FrameContext, OutputProfile, now_ms

CROSSING_SCHEMA = "parking.crossing/1"
OCCUPANCY_SCHEMA = "parking.occupancy/1"
SLOTS_SCHEMA = "parking.slots/1"
HARD_MAX_FACTOR = 2
_SEQ_RESERVE = 64


def _atomic_write_json(path: Path, data: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix + ".tmp")
    raw = json.dumps(data, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
    with open(tmp, "wb") as fh:
        fh.write(raw)
        fh.flush()
        os.fsync(fh.fileno())
    os.replace(tmp, path)


class _SeqAllocator:
    """Monotonic per-camera seq allocator with optional atomic high-water persistence."""

    def __init__(self, state_dir: Path | None) -> None:
        self._path = None if state_dir is None else state_dir / "seq.json"
        self._seq = self._reserved = 0
        if self._path is not None:
            try:
                loaded = json.loads(self._path.read_text(encoding="utf-8"))
                self._seq = self._reserved = max(0, int(loaded.get("reserved", 0)))
            except (OSError, ValueError, TypeError):
                self._seq = self._reserved = 0

    def next(self) -> int:
        if self._path is not None and self._seq >= self._reserved:
            self._reserved += _SEQ_RESERVE
            _atomic_write_json(self._path, {"reserved": self._reserved})
        val = self._seq
        self._seq += 1
        return val


def _make_envelope(schema: str, site_id: str, camera_id: str, ts_ms: int, seq: int) -> dict[str, Any]:
    return {
        "schema": schema,
        "event_id": str(uuid.uuid4()),
        "site_id": site_id,
        "camera_id": camera_id,
        "ts": max(0, int(ts_ms)),
        "seq": int(seq),
        "replayed": False,
    }


def _resolve_state_dir(out_opts: Mapping[str, Any], stream_id: str) -> Path | None:
    raw = str(out_opts.get("state_dir", "") or "").strip()
    return None if not raw else Path(raw) / stream_id


class ParkingCountingV1Profile(OutputProfile):
    """Thin parking.crossing/1 + retained parking.occupancy/1 adapter over native line_cross."""

    name = "parking_counting_v1"

    def __init__(
        self,
        *,
        vb_config: Mapping[str, Any],
        today_fn: Callable[[], str] | None = None,
        client_factory=None,
        **_: Any,
    ) -> None:
        mqtt = vb_config["mqtt"]
        out_opts = (vb_config["app"].get("options") or {}).get("output") or {}
        self.device_id = str(vb_config["device_id"])
        self.stream_id = str(vb_config["streams"][0]["stream_id"])
        self.site_id = str(out_opts.get("site_id", "default-site"))
        self.capacity = max(0, int(out_opts.get("capacity", 50)))
        self.entry_direction = str(out_opts.get("entry_direction", "forward"))
        self._today_fn = today_fn or (lambda: datetime.date.today().isoformat())
        self._state_dir = _resolve_state_dir(out_opts, self.stream_id)
        self._seq = _SeqAllocator(self._state_dir)
        self._lock = threading.Lock()
        self.occupancy = max(0, min(int(out_opts.get("initial_occupancy", 0)), self.capacity * HARD_MAX_FACTOR))
        self.in_today = self.out_today = 0
        self.day = self._today_fn()
        self._load_occupancy()
        self._maybe_rollover(persist=False)

        base = str(mqtt["topic_root"]).rstrip("/")
        self.topic_crossing = f"{base}/crossing"
        self.topic_occupancy = f"{base}/occupancy"
        self.mqtt = BoundedMqttPublisher(
            host=str(mqtt.get("host", "")), port=int(mqtt.get("port", 1883)),
            username=str(mqtt.get("username", "")), password=str(mqtt.get("password", "")),
            client_id=f"park-cnt-{self.device_id}-{self.stream_id}",
            keepalive=int(mqtt.get("keepalive_s", 30)),
            on_connect=lambda _c: self._publish_occupancy("boot", now_ms(), coalesced=True),
            client_factory=client_factory,
        )

    def _load_occupancy(self) -> None:
        if self._state_dir is None:
            return
        try:
            data = json.loads((self._state_dir / "occupancy.json").read_text(encoding="utf-8"))
            self.occupancy = max(0, min(int(data["occupancy"]), self.capacity * HARD_MAX_FACTOR))
            self.in_today = max(0, int(data.get("in_today", 0)))
            self.out_today = max(0, int(data.get("out_today", 0)))
            self.day = str(data.get("day") or self.day)
        except (OSError, ValueError, KeyError, TypeError):
            pass

    def _persist_occupancy(self) -> None:
        if self._state_dir is not None:
            _atomic_write_json(self._state_dir / "occupancy.json", {
                "occupancy": self.occupancy, "in_today": self.in_today,
                "out_today": self.out_today, "day": self.day,
            })

    def _maybe_rollover(self, *, persist: bool = True) -> bool:
        today = self._today_fn()
        if today == self.day:
            return False
        self.day, self.in_today, self.out_today = today, 0, 0
        if persist:
            self._persist_occupancy()
        return True

    def _occupancy_payload(self, reason: str, ts_ms: int) -> dict[str, Any]:
        return {
            **_make_envelope(OCCUPANCY_SCHEMA, self.site_id, self.stream_id, ts_ms, self._seq.next()),
            "occupancy": self.occupancy,
            "capacity": self.capacity,
            "free": max(self.capacity - self.occupancy, 0),
            "in_today": self.in_today,
            "out_today": self.out_today,
            "reason": reason,
        }

    def _publish_occupancy(self, reason: str, ts_ms: int, *, coalesced: bool = False) -> dict[str, Any]:
        with self._lock:
            payload = self._occupancy_payload(reason, ts_ms)
        if coalesced:
            self.mqtt.publish_status_latest(self.topic_occupancy, payload, qos=1, retain=True)
        else:
            self.mqtt.publish(self.topic_occupancy, payload, qos=1, retain=True)
        return payload

    def connect(self) -> None:
        self.mqtt.connect()

    def emit_frame(self, ctx: FrameContext) -> list[tuple[str, dict[str, Any]]]:
        emitted: list[tuple[str, dict[str, Any]]] = []
        rollover_msg: dict[str, Any] | None = None
        with self._lock:
            if self._maybe_rollover():
                rollover_msg = self._occupancy_payload("daily_rollover", ctx.wall_ms)
        if rollover_msg is not None:
            emitted.append((self.topic_occupancy, rollover_msg))
            self.mqtt.publish(self.topic_occupancy, rollover_msg, qos=1, retain=True)
        for ev in ctx.events:
            if str(ev.get("type", "")) != "line_cross":
                continue
            fields = ev.get("fields") or {}
            raw_dir = str(fields.get("direction", ""))
            if raw_dir not in ("forward", "backward"):
                continue
            cid = fields.get("class_id")
            if isinstance(cid, bool) or not isinstance(cid, int) or cid not in VEHICLE_CLASS_MAP:
                continue
            vcls = VEHICLE_CLASS_MAP[cid]
            direction = "in" if raw_dir == self.entry_direction else "out"
            raw_conf = fields.get("score", 0.0)
            conf = float(raw_conf) if isinstance(raw_conf, (int, float)) and not isinstance(raw_conf, bool) else 0.0
            conf = max(0.0, min(1.0, conf)) if math.isfinite(conf) else 0.0
            with self._lock:
                self._maybe_rollover()
                self.occupancy = max(0, min(self.occupancy + (1 if direction == "in" else -1), self.capacity * HARD_MAX_FACTOR))
                if direction == "in":
                    self.in_today += 1
                else:
                    self.out_today += 1
                self._persist_occupancy()
                free_after = max(self.capacity - self.occupancy, 0)
                cross_msg = {
                    **_make_envelope(CROSSING_SCHEMA, self.site_id, self.stream_id, ctx.wall_ms, self._seq.next()),
                    "direction": direction,
                    "track_id": max(0, int(ev.get("track_id", 0))),
                    "vehicle_class": vcls,
                    "confidence": round(conf, 4),
                    "occupancy_after": self.occupancy,
                    "free_after": free_after,
                }
                occ_msg = self._occupancy_payload("crossing", ctx.wall_ms)
            self.mqtt.publish(self.topic_crossing, cross_msg, qos=1, retain=False)
            self.mqtt.publish(self.topic_occupancy, occ_msg, qos=1, retain=True)
            emitted.extend(((self.topic_crossing, cross_msg), (self.topic_occupancy, occ_msg)))
        return emitted

    def shutdown(self) -> None:
        self.mqtt.mark_closing()
        self.mqtt.disconnect(timeout=1.0)


class ParkingSlotsV1Profile(OutputProfile):
    """Thin retained parking.slots/1 adapter over native libvb_algo_c slot_coverage."""

    name = "parking_slots_v1"

    def __init__(
        self,
        *,
        vb_config: Mapping[str, Any],
        stream_state_fn: Callable[[], str] | None = None,
        client_factory=None,
        **_: Any,
    ) -> None:
        mqtt = vb_config["mqtt"]
        out_opts = (vb_config["app"].get("options") or {}).get("output") or {}
        self.device_id = str(vb_config["device_id"])
        self.stream_id = str(vb_config["streams"][0]["stream_id"])
        self.site_id = str(out_opts.get("site_id", "default-site"))
        self.unknown_after_s = max(0.5, float(out_opts.get("unknown_after_s", 10.0)))
        self.stream_state_fn = stream_state_fn or (lambda: "running")
        self._seq = _SeqAllocator(_resolve_state_dir(out_opts, self.stream_id))
        self._lock = threading.Lock()
        self._down_since: float | None = None
        self._stream_ok = True
        self._saved_states: dict[str, dict[str, Any]] | None = None
        now = now_ms()
        self._slots: dict[str, dict[str, Any]] = {}
        for an in (vb_config["streams"][0].get("options") or {}).get("analyzers") or ():
            if an.get("name") == "slot_coverage":
                for s in (an.get("config") or {}).get("slots") or ():
                    sid = str(s["id"])
                    self._slots[sid] = {"id": sid, "state": "unknown", "since": now, "cover": 0.0}

        base = str(mqtt["topic_root"]).rstrip("/")
        self.topic_slots = f"{base}/slots"
        self.mqtt = BoundedMqttPublisher(
            host=str(mqtt.get("host", "")), port=int(mqtt.get("port", 1883)),
            username=str(mqtt.get("username", "")), password=str(mqtt.get("password", "")),
            client_id=f"park-slt-{self.device_id}-{self.stream_id}",
            keepalive=int(mqtt.get("keepalive_s", 30)),
            on_connect=lambda _c: self._publish_slots_snapshot([], coalesced=True),
            client_factory=client_factory,
        )

    def _slots_payload(self, changed: list[str], ts_ms: int) -> dict[str, Any]:
        items = [dict(self._slots[k]) for k in self._slots]
        occ = sum(1 for x in items if x["state"] == "occupied")
        free = sum(1 for x in items if x["state"] == "free")
        unk = len(items) - occ - free
        return {
            **_make_envelope(SLOTS_SCHEMA, self.site_id, self.stream_id, ts_ms, self._seq.next()),
            "changed": list(changed),
            "slots": items,
            "occupied": occ,
            "free": free,
            "unknown": unk,
            "stream_ok": self._stream_ok,
        }

    def _publish_slots_snapshot(self, changed: list[str], *, coalesced: bool = False) -> dict[str, Any]:
        with self._lock:
            payload = self._slots_payload(changed, now_ms())
        if coalesced:
            self.mqtt.publish_status_latest(self.topic_slots, payload, qos=1, retain=True)
        else:
            self.mqtt.publish(self.topic_slots, payload, qos=1, retain=True)
        return payload

    def connect(self) -> None:
        self.mqtt.connect()

    def publish_status_if_due(self) -> None:
        state = self.stream_state_fn()
        mono = time.monotonic()
        publish_msg: dict[str, Any] | None = None
        with self._lock:
            if state == "running":
                self._down_since = None
                if not self._stream_ok:
                    self._stream_ok = True
                    if self._saved_states is not None:
                        self._slots = {k: dict(v) for k, v in self._saved_states.items()}
                        self._saved_states = None
                    publish_msg = self._slots_payload([], now_ms())
            else:
                if self._down_since is None:
                    self._down_since = mono
                elif self._stream_ok and (mono - self._down_since) >= self.unknown_after_s:
                    self._saved_states = {k: dict(v) for k, v in self._slots.items()}
                    ts = now_ms()
                    changed = [k for k, v in self._slots.items() if v["state"] != "unknown"]
                    for v in self._slots.values():
                        v["state"], v["since"], v["cover"] = "unknown", ts, 0.0
                    self._stream_ok = False
                    publish_msg = self._slots_payload(changed, ts)
        if publish_msg is not None:
            self.mqtt.publish(self.topic_slots, publish_msg, qos=1, retain=True)

    def emit_frame(self, ctx: FrameContext) -> list[tuple[str, dict[str, Any]]]:
        changed: list[str] = []
        with self._lock:
            self._down_since = None
            if not self._stream_ok:
                self._stream_ok = True
                self._saved_states = None
            for ev in ctx.events:
                if str(ev.get("type", "")) != "slot_change":
                    continue
                fields = ev.get("fields") or {}
                sid = str(fields.get("slot_id", ""))
                st = str(fields.get("state", "unknown"))
                if not sid or sid not in self._slots or st not in ("occupied", "free", "unknown"):
                    continue
                raw_cov = fields.get("coverage", 0.0)
                cov = float(raw_cov) if isinstance(raw_cov, (int, float)) and not isinstance(raw_cov, bool) else 0.0
                cover = max(0.0, min(1.0, cov)) if math.isfinite(cov) else 0.0
                self._slots[sid] = {"id": sid, "state": st, "since": max(0, int(ctx.wall_ms)), "cover": round(cover, 4)}
                if sid not in changed:
                    changed.append(sid)
            if not changed:
                return []
            payload = self._slots_payload(changed, ctx.wall_ms)
        self.mqtt.publish(self.topic_slots, payload, qos=1, retain=True)
        return [(self.topic_slots, payload)]

    def shutdown(self) -> None:
        self.mqtt.mark_closing()
        self.mqtt.disconnect(timeout=1.0)
