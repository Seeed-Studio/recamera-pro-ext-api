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

from config_checks import ConfigError, VEHICLE_CLASS_MAP, resolve_safe_state_dir

from .base import BoundedMqttPublisher, FrameContext, OutputProfile, now_ms

CROSSING_SCHEMA = "parking.crossing/1"
OCCUPANCY_SCHEMA = "parking.occupancy/1"
SLOTS_SCHEMA = "parking.slots/1"
HARD_MAX_FACTOR = 2
_SEQ_RESERVE = 64
_APP_ID = "vision-generic"


def _fsync_dir(directory: Path) -> None:
    fd = os.open(str(directory), os.O_RDONLY | getattr(os, "O_DIRECTORY", 0))
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def _atomic_write_json(path: Path, data: dict[str, Any], *, root: Path) -> None:
    if path.is_symlink() or os.path.commonpath([str(root), os.path.realpath(path)]) != str(root):
        raise ConfigError(f"refusing to write outside state root: {path}")
    path.parent.mkdir(parents=True, exist_ok=True)
    if os.path.commonpath([str(root), os.path.realpath(path.parent)]) != str(root):
        raise ConfigError(f"state parent escaped root: {path.parent}")
    tmp = path.with_suffix(path.suffix + ".tmp")
    if tmp.is_symlink():
        raise ConfigError(f"refusing to overwrite symlink: {tmp}")
    raw = json.dumps(data, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
    with open(tmp, "wb") as fh:
        fh.write(raw)
        fh.flush()
        os.fsync(fh.fileno())
    os.replace(tmp, path)
    _fsync_dir(path.parent)


def _read_state_json(path: Path, *, root: Path, site_id: str, camera_id: str) -> dict[str, Any] | None:
    if path.is_symlink():
        raise ConfigError(f"state file may not be a symlink: {path}")
    real_p = os.path.realpath(path)
    if os.path.commonpath([str(root), real_p]) != str(root):
        raise ConfigError(f"state file escapes root: {path}")
    try:
        raw = path.read_text(encoding="utf-8")
    except FileNotFoundError:
        return None
    except OSError as exc:
        raise ConfigError(f"failed to read state file {path}: {exc}") from exc
    try:
        data = json.loads(raw)
    except ValueError as exc:
        raise ConfigError(f"corrupt JSON in state file {path}: {exc}") from exc
    if not isinstance(data, dict):
        raise ConfigError(f"state file {path} must contain a JSON object")
    if data.get("site_id") != site_id or data.get("camera_id") != camera_id:
        raise ConfigError(
            f"state file {path} identity mismatch: expected ({site_id!r}, {camera_id!r}), "
            f"got ({data.get('site_id')!r}, {data.get('camera_id')!r})"
        )
    return data


def _require_nonneg_int(data: Mapping[str, Any], key: str, path: Path) -> int:
    val = data.get(key)
    if isinstance(val, bool) or not isinstance(val, int) or val < 0:
        raise ConfigError(f"state file {path} field {key!r} must be a non-negative integer, got {val!r}")
    return val


def _validate_occupancy_record(data: Mapping[str, Any], path: Path) -> tuple[int, int, int, str]:
    occ = _require_nonneg_int(data, "occupancy", path)
    in_td = _require_nonneg_int(data, "in_today", path)
    out_td = _require_nonneg_int(data, "out_today", path)
    day = data.get("day")
    if not isinstance(day, str):
        raise ConfigError(f"state file {path} field 'day' must be an ISO date string")
    try:
        datetime.date.fromisoformat(day)
    except ValueError as exc:
        raise ConfigError(f"state file {path} field 'day' is not ISO date: {day!r}") from exc
    return occ, in_td, out_td, day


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


def _open_state_dir(out_opts: Mapping[str, Any], site_id: str, stream_id: str) -> Path:
    resolved = Path(resolve_safe_state_dir(
        str(out_opts.get("state_dir", "") or ""),
        app_id=_APP_ID, site_id=site_id, stream_id=stream_id,
    ))
    try:
        resolved.mkdir(parents=True, exist_ok=True)
    except OSError as exc:
        raise ConfigError(f"cannot create parking state dir {resolved}: {exc}") from exc
    return resolved


def preflight_parking_state(profile: str, out_opts: Mapping[str, Any], stream_id: str) -> Path:
    """Validate state directory writability and existing persisted state before NPU load."""
    site_id = str(out_opts["site_id"])
    state_dir = _open_state_dir(out_opts, site_id, stream_id)
    seq_data = _read_state_json(state_dir / "seq.json", root=state_dir, site_id=site_id, camera_id=stream_id)
    if seq_data is not None:
        _require_nonneg_int(seq_data, "reserved", state_dir / "seq.json")
    if profile == "parking_counting_v1":
        occ_path = state_dir / "occupancy.json"
        occ_data = _read_state_json(occ_path, root=state_dir, site_id=site_id, camera_id=stream_id)
        if occ_data is not None:
            _validate_occupancy_record(occ_data, occ_path)
            if seq_data is None:
                raise ConfigError(
                    f"inconsistent parking state in {state_dir}: occupancy.json exists without seq.json; refusing seq reset"
                )
    return state_dir


class _SeqAllocator:
    """Persistent monotonic per-(site, camera) seq allocator with atomic durable reservation."""

    def __init__(self, state_dir: Path, site_id: str, camera_id: str, *, require_if_occ_exists: bool = False) -> None:
        self._root = state_dir
        self._path = state_dir / "seq.json"
        self._site_id = site_id
        self._camera_id = camera_id
        self._seq = self._reserved = 0
        loaded = _read_state_json(self._path, root=state_dir, site_id=site_id, camera_id=camera_id)
        if loaded is not None:
            self._seq = self._reserved = _require_nonneg_int(loaded, "reserved", self._path)
        elif require_if_occ_exists and (state_dir / "occupancy.json").exists():
            raise ConfigError(
                f"inconsistent parking state in {state_dir}: occupancy.json exists without seq.json; refusing seq reset"
            )

    def next(self) -> int:
        if self._seq >= self._reserved:
            proposed = self._reserved + _SEQ_RESERVE
            _atomic_write_json(
                self._path,
                {"site_id": self._site_id, "camera_id": self._camera_id, "reserved": proposed},
                root=self._root,
            )
            self._reserved = proposed
        val = self._seq
        self._seq += 1
        return val


class ParkingCountingV1Profile(OutputProfile):
    """Thin transactional parking.crossing/1 + retained parking.occupancy/1 adapter over line_cross."""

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
        self._state_dir = _open_state_dir(out_opts, self.site_id, self.stream_id)
        self._seq = _SeqAllocator(self._state_dir, self.site_id, self.stream_id, require_if_occ_exists=True)
        self._lock = threading.Lock()
        self.occupancy = max(0, min(int(out_opts.get("initial_occupancy", 0)), self.capacity * HARD_MAX_FACTOR))
        self.in_today = self.out_today = 0
        self.day = self._today_fn()
        self._load_occupancy()

        base = str(mqtt["topic_root"]).rstrip("/")
        self.topic_crossing = f"{base}/crossing"
        self.topic_occupancy = f"{base}/occupancy"
        self.mqtt = BoundedMqttPublisher(
            host=str(mqtt.get("host", "")), port=int(mqtt.get("port", 1883)),
            username=str(mqtt.get("username", "")), password=str(mqtt.get("password", "")),
            client_id=f"park-cnt-{self.device_id}-{self.stream_id}",
            keepalive=int(mqtt.get("keepalive_s", 30)),
            on_connect=lambda _c: self._publish_occupancy("boot", now_ms()),
            client_factory=client_factory,
        )

    def _load_occupancy(self) -> None:
        path = self._state_dir / "occupancy.json"
        data = _read_state_json(path, root=self._state_dir, site_id=self.site_id, camera_id=self.stream_id)
        if data is None:
            return
        occ, in_td, out_td, day = _validate_occupancy_record(data, path)
        self.occupancy = min(occ, self.capacity * HARD_MAX_FACTOR)
        self.in_today, self.out_today, self.day = in_td, out_td, day

    def _persist_occupancy_values(self, occ: int, in_td: int, out_td: int, day: str) -> None:
        _atomic_write_json(self._state_dir / "occupancy.json", {
            "site_id": self.site_id, "camera_id": self.stream_id,
            "occupancy": occ, "in_today": in_td, "out_today": out_td, "day": day,
        }, root=self._state_dir)

    def _occupancy_msg(self, reason: str, ts_ms: int, seq: int) -> dict[str, Any]:
        return {
            **_make_envelope(OCCUPANCY_SCHEMA, self.site_id, self.stream_id, ts_ms, seq),
            "occupancy": self.occupancy,
            "capacity": self.capacity,
            "free": max(self.capacity - self.occupancy, 0),
            "in_today": self.in_today,
            "out_today": self.out_today,
            "reason": reason,
        }

    def _rollover_locked(self, ts_ms: int) -> dict[str, Any] | None:
        today = self._today_fn()
        if today == self.day:
            return None
        seq = self._seq.next()
        self._persist_occupancy_values(self.occupancy, 0, 0, today)
        self.day, self.in_today, self.out_today = today, 0, 0
        payload = self._occupancy_msg("daily_rollover", ts_ms, seq)
        self.mqtt.publish(self.topic_occupancy, payload, qos=1, retain=True, queue_offline=True)
        return payload

    def _publish_occupancy(self, reason: str, ts_ms: int) -> dict[str, Any]:
        with self._lock:
            seq = self._seq.next()
            payload = self._occupancy_msg(reason, ts_ms, seq)
            self.mqtt.publish(self.topic_occupancy, payload, qos=1, retain=True, queue_offline=True)
        return payload

    def connect(self) -> None:
        self.mqtt.connect()

    def publish_status_if_due(self) -> None:
        with self._lock:
            self._rollover_locked(now_ms())

    def emit_frame(self, ctx: FrameContext) -> list[tuple[str, dict[str, Any]]]:
        emitted: list[tuple[str, dict[str, Any]]] = []
        with self._lock:
            if (roll_msg := self._rollover_locked(ctx.wall_ms)) is not None:
                emitted.append((self.topic_occupancy, roll_msg))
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
                if (roll_msg := self._rollover_locked(ctx.wall_ms)) is not None:
                    emitted.append((self.topic_occupancy, roll_msg))
                # Reserve seq and persist proposed counters BEFORE committing in-memory state or publishing.
                cross_seq = self._seq.next()
                occ_seq = self._seq.next()
                next_occ = max(0, min(self.occupancy + (1 if direction == "in" else -1), self.capacity * HARD_MAX_FACTOR))
                next_in = self.in_today + (1 if direction == "in" else 0)
                next_out = self.out_today + (0 if direction == "in" else 1)
                self._persist_occupancy_values(next_occ, next_in, next_out, self.day)
                self.occupancy, self.in_today, self.out_today = next_occ, next_in, next_out
                free_after = max(self.capacity - self.occupancy, 0)
                cross_msg = {
                    **_make_envelope(CROSSING_SCHEMA, self.site_id, self.stream_id, ctx.wall_ms, cross_seq),
                    "direction": direction,
                    "track_id": max(0, int(ev.get("track_id", 0))),
                    "vehicle_class": vcls,
                    "confidence": round(conf, 4),
                    "occupancy_after": self.occupancy,
                    "free_after": free_after,
                }
                occ_msg = self._occupancy_msg("crossing", ctx.wall_ms, occ_seq)
                self.mqtt.publish(self.topic_crossing, cross_msg, qos=1, retain=False, queue_offline=True)
                self.mqtt.publish(self.topic_occupancy, occ_msg, qos=1, retain=True, queue_offline=True)
                emitted.extend(((self.topic_crossing, cross_msg), (self.topic_occupancy, occ_msg)))
        return emitted

    def shutdown(self) -> None:
        self.mqtt.mark_closing()
        self.mqtt.disconnect(timeout=1.0)


class ParkingSlotsV1Profile(OutputProfile):
    """Thin transactional retained parking.slots/1 adapter over native slot_coverage."""

    name = "parking_slots_v1"

    def __init__(
        self,
        *,
        vb_config: Mapping[str, Any],
        stream_state_fn: Callable[[], str] | None = None,
        last_frame_mono_fn: Callable[[], float | None] | None = None,
        client_factory=None,
        **_: Any,
    ) -> None:
        mqtt = vb_config["mqtt"]
        out_opts = (vb_config["app"].get("options") or {}).get("output") or {}
        self.device_id = str(vb_config["device_id"])
        self.stream_id = str(vb_config["streams"][0]["stream_id"])
        self.site_id = str(out_opts.get("site_id", "default-site"))
        self.unknown_after_s = max(0.5, float(out_opts.get("unknown_after_s", 10.0)))
        self.stream_state_fn = stream_state_fn
        self._last_frame_mono_fn = last_frame_mono_fn
        self._started_mono = time.monotonic()
        state_dir = _open_state_dir(out_opts, self.site_id, self.stream_id)
        self._seq = _SeqAllocator(state_dir, self.site_id, self.stream_id)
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
            on_connect=lambda _c: self._publish_slots_snapshot([]),
            client_factory=client_factory,
        )

    def _build_slots_payload(
        self, slots_map: Mapping[str, dict[str, Any]], stream_ok: bool, changed: list[str], ts_ms: int, seq: int
    ) -> dict[str, Any]:
        items = [dict(slots_map[k]) for k in slots_map]
        occ = sum(1 for x in items if x["state"] == "occupied")
        free = sum(1 for x in items if x["state"] == "free")
        return {
            **_make_envelope(SLOTS_SCHEMA, self.site_id, self.stream_id, ts_ms, seq),
            "changed": list(changed),
            "slots": items,
            "occupied": occ,
            "free": free,
            "unknown": len(items) - occ - free,
            "stream_ok": stream_ok,
        }

    def _publish_slots_snapshot(self, changed: list[str]) -> dict[str, Any]:
        with self._lock:
            seq = self._seq.next()
            payload = self._build_slots_payload(self._slots, self._stream_ok, changed, now_ms(), seq)
            self.mqtt.publish(self.topic_slots, payload, qos=1, retain=True, queue_offline=True)
        return payload

    def _is_stale(self, mono: float) -> bool:
        if self.stream_state_fn is not None and self.stream_state_fn() == "stopped":
            return True
        if self._last_frame_mono_fn is not None:
            last = self._last_frame_mono_fn()
            ref = self._started_mono if last is None else last
            return (mono - ref) >= self.unknown_after_s
        if self.stream_state_fn is not None and self.stream_state_fn() != "running":
            if self._down_since is None:
                self._down_since = mono
            return (mono - self._down_since) >= self.unknown_after_s
        self._down_since = None
        return False

    def connect(self) -> None:
        self.mqtt.connect()

    def publish_status_if_due(self) -> None:
        mono = time.monotonic()
        with self._lock:
            stale = self._is_stale(mono)
            if not stale and not self._stream_ok:
                seq = self._seq.next()
                restored = {k: dict(v) for k, v in (self._saved_states or self._slots).items()}
                self._slots, self._saved_states, self._stream_ok = restored, None, True
                payload = self._build_slots_payload(self._slots, True, [], now_ms(), seq)
                self.mqtt.publish(self.topic_slots, payload, qos=1, retain=True, queue_offline=True)
            elif stale and self._stream_ok:
                seq = self._seq.next()
                saved = {k: dict(v) for k, v in self._slots.items()}
                ts = now_ms()
                changed = [k for k, v in self._slots.items() if v["state"] != "unknown"]
                next_slots = {k: {"id": k, "state": "unknown", "since": ts, "cover": 0.0} for k in self._slots}
                self._saved_states, self._slots, self._stream_ok = saved, next_slots, False
                payload = self._build_slots_payload(self._slots, False, changed, ts, seq)
                self.mqtt.publish(self.topic_slots, payload, qos=1, retain=True, queue_offline=True)

    def emit_frame(self, ctx: FrameContext) -> list[tuple[str, dict[str, Any]]]:
        changed: list[str] = []
        with self._lock:
            self._down_since = None
            recovering = not self._stream_ok
            next_slots = {
                k: dict(v) for k, v in (self._saved_states if recovering and self._saved_states is not None else self._slots).items()
            }
            for ev in ctx.events:
                if str(ev.get("type", "")) != "slot_change":
                    continue
                fields = ev.get("fields") or {}
                sid = str(fields.get("slot_id", ""))
                st = str(fields.get("state", "unknown"))
                if not sid or sid not in next_slots or st not in ("occupied", "free", "unknown"):
                    continue
                raw_cov = fields.get("coverage", 0.0)
                cov = float(raw_cov) if isinstance(raw_cov, (int, float)) and not isinstance(raw_cov, bool) else 0.0
                cover = max(0.0, min(1.0, cov)) if math.isfinite(cov) else 0.0
                next_slots[sid] = {"id": sid, "state": st, "since": max(0, int(ctx.wall_ms)), "cover": round(cover, 4)}
                if sid not in changed:
                    changed.append(sid)
            if not changed and not recovering:
                return []
            # Reserve seq BEFORE committing recovery or slot transitions.
            seq = self._seq.next()
            self._slots, self._stream_ok, self._saved_states = next_slots, True, None
            payload = self._build_slots_payload(self._slots, True, changed, ctx.wall_ms, seq)
            self.mqtt.publish(self.topic_slots, payload, qos=1, retain=True, queue_offline=True)
        return [(self.topic_slots, payload)]

    def shutdown(self) -> None:
        self.mqtt.mark_closing()
        self.mqtt.disconnect(timeout=1.0)
