"""supervision-count v0.2 -- block-style pipeline engine (kit-native).

Five-stage abstraction copied from the supervision ecosystem:
    detector -> tracker -> [analyzer]* -> [annotator]* -> [sink]*

Every component = params (JSON-editable) + internal state + stats() + enabled.
FrameContext carries dets -> tracks -> events between stages; geometry is
normalised [0,1] (resolution independent, same as kit.logic).

Config lives in appdata/pipeline.json; hot reload rebuilds components at a
frame boundary but KEEPS the instance (and its state) of every component whose
id+type+params+enabled signature is unchanged. Changed geometry therefore
resets only that component's counters (v0.1 / retail policy).

Zero third-party wheels: kit.logic Tracker/LineCounter/ZoneCounter + cv2/numpy.
"""
from __future__ import annotations

import copy
import json
import os
import threading
import time
from collections import deque

import cv2
import numpy as np

from kit.logic.tracker import Tracker, TrackerConfig

from flow_core import rss_mb, board_avail_mb


class ConfigError(ValueError):
    """Invalid pipeline config (UI answers 400 with str(exc))."""


REGISTRY: dict = {}


def register(cls):
    REGISTRY[cls.type_name] = cls
    return cls


def _ensure_loaded():
    if not REGISTRY:
        import components  # noqa: F401  (registers analyzers + annotators)
        import sinks       # noqa: F401  (registers sinks)


class Component:
    kind = "analyzer"          # analyzer | annotator | sink
    type_name = ""

    def __init__(self, cid, params, enabled=True):
        self.id = cid
        self.params = copy.deepcopy(params or {})
        self.enabled = bool(enabled)

    @classmethod
    def validate_params(cls, p):
        """Return a normalised copy of params or raise ConfigError."""
        return dict(p or {})

    def process(self, ctx):      # analyzers / sinks
        pass

    def draw(self, ctx, img):    # annotators (img is RGB uint8, modified in place)
        pass

    def stats(self) -> dict:
        return {}

    def state_snapshot(self):
        return None

    def state_restore(self, data):
        pass

    def signature(self) -> str:
        return json.dumps({"t": self.type_name, "p": self.params,
                           "e": self.enabled}, sort_keys=True)


class FrameContext:
    """Per-frame data carrier shared by all stages."""

    def __init__(self, w, h, t, dt, frame_rgb, dets, tracks):
        self.w = w
        self.h = h
        self.t = t
        self.dt = dt
        self.frame = frame_rgb
        self.dets = dets
        self.tracks = tracks
        self.events = []          # dicts: {"type","track_id",...}
        self.store = {}           # cross-component artifacts (zone_ids, dwell,
        #                           heat:<id>, speeds, ...)
        self.jpeg = None
        self.publish_stats = False


# ---------------- validation helpers ----------------
def _num(p, key, default, lo, hi):
    v = p.get(key, default)
    if not isinstance(v, (int, float)) or isinstance(v, bool):
        raise ConfigError(f"{key}: must be a number")
    v = float(v)
    if not (lo <= v <= hi):
        raise ConfigError(f"{key}: must be in [{lo}, {hi}]")
    return v


def _point(v, what="point"):
    if (not isinstance(v, (list, tuple)) or len(v) != 2
            or not all(isinstance(c, (int, float)) and not isinstance(c, bool)
                       for c in v)):
        raise ConfigError(f"{what}: must be [x, y] numbers")
    x, y = float(v[0]), float(v[1])
    if not (0.0 <= x <= 1.0 and 0.0 <= y <= 1.0):
        raise ConfigError(f"{what}: coordinates must be normalised [0,1]")
    return [x, y]


def _polygon(v, what="polygon", min_pts=3, max_pts=12):
    if not isinstance(v, (list, tuple)) or not (min_pts <= len(v) <= max_pts):
        raise ConfigError(f"{what}: needs {min_pts}..{max_pts} points")
    return [_point(p, what) for p in v]


_TRACKER_KEYS = {
    "iou_threshold": (0.0, 0.95), "dist_threshold": (0.0, 1.0),
    "max_lost_frames_center": (0, 600), "max_lost_frames_edge": (0, 600),
    "dist_fallback_max_lost": (0, 60), "vel_alpha": (0.0, 1.0),
    "vel_alpha_sudden": (0.0, 1.0), "velocity_zero_threshold": (0.0, 100.0),
    "edge_margin": (0.0, 0.49), "min_frames_for_count": (0, 300),
    "assumed_fps": (1.0, 60.0),
}
_STAGES = ("analyzers", "annotators", "sinks")
_MAX_PER_STAGE = 16


def normalize_config(cfg) -> dict:
    """Validate + normalise a full pipeline config; raise ConfigError."""
    _ensure_loaded()
    if not isinstance(cfg, dict):
        raise ConfigError("config must be a JSON object")
    out = {}
    det = cfg.get("detector") or {}
    if not isinstance(det, dict):
        raise ConfigError("detector must be an object")
    classes = det.get("classes", [0])
    if (not isinstance(classes, list) or not classes
            or not all(isinstance(c, int) and not isinstance(c, bool)
                       and 0 <= c <= 79 for c in classes)):
        raise ConfigError("detector.classes: non-empty list of COCO ids 0..79")
    out["detector"] = {
        "classes": sorted(set(classes)),
        "conf": _num(det, "conf", 0.25, 0.05, 0.95),
        "iou": _num(det, "iou", 0.45, 0.05, 0.95),
    }
    tr = cfg.get("tracker") or {}
    if not isinstance(tr, dict):
        raise ConfigError("tracker must be an object")
    tr_out = {}
    for k, v in tr.items():
        if k not in _TRACKER_KEYS:
            raise ConfigError(f"tracker.{k}: unknown key")
        lo, hi = _TRACKER_KEYS[k]
        tr_out[k] = _num(tr, k, getattr(TrackerConfig(), k), lo, hi)
    out["tracker"] = tr_out
    seen = set()
    for stage in _STAGES:
        entries = cfg.get(stage) or []
        if not isinstance(entries, list):
            raise ConfigError(f"{stage} must be a list")
        if len(entries) > _MAX_PER_STAGE:
            raise ConfigError(f"{stage}: max {_MAX_PER_STAGE} components")
        norm = []
        for e in entries:
            if not isinstance(e, dict):
                raise ConfigError(f"{stage}: entry must be an object")
            cid = e.get("id")
            if (not isinstance(cid, str) or not cid
                    or len(cid) > 32
                    or not all(c.isalnum() or c in "_-" for c in cid)):
                raise ConfigError(f"{stage}: id must be 1..32 chars [a-zA-Z0-9_-]")
            if cid in seen:
                raise ConfigError(f"duplicate component id {cid!r}")
            seen.add(cid)
            tname = e.get("type")
            cls = REGISTRY.get(tname)
            if cls is None:
                raise ConfigError(f"{stage}.{cid}: unknown type {tname!r}")
            if cls.kind != stage[:-1]:
                raise ConfigError(f"{stage}.{cid}: type {tname!r} is a {cls.kind}")
            enabled = e.get("enabled", True)
            if not isinstance(enabled, bool):
                raise ConfigError(f"{stage}.{cid}.enabled must be boolean")
            params = e.get("params") or {}
            if not isinstance(params, dict):
                raise ConfigError(f"{stage}.{cid}.params must be an object")
            norm.append({"id": cid, "type": tname, "enabled": enabled,
                         "params": cls.validate_params(params)})
        out[stage] = norm
    pn = cfg.get("preset_name")
    if pn is not None:
        if not isinstance(pn, str):
            raise ConfigError("preset_name must be a string")
        out["preset_name"] = pn
    return out


class PipelineEngine:
    """Thread-safe block engine: frame loop updates, HTTP threads read."""

    def __init__(self, data_root, config=None):
        _ensure_loaded()
        self.lock = threading.RLock()
        self.data_root = data_root
        os.makedirs(data_root, exist_ok=True)
        self.hub = None
        self.err = None
        self.events = deque(maxlen=200)
        self.frames = 0
        self.fps = 0.0
        self._fps_n = 0
        self._fps_t = time.monotonic()
        self.started = time.monotonic()
        self.last_t = None
        self.stream_w = 0
        self.stream_h = 0
        self.people_now = 0
        self.config = normalize_config(config if config is not None
                                       else _default_config())
        self._build(None)

    # ---------------- construction / hot reload ----------------
    def _build(self, old_comps):
        tr_cfg = TrackerConfig(**self.config.get("tracker", {}))
        self.tracker = Tracker(tr_cfg)
        self._comps = {}
        for stage in _STAGES:
            lst = []
            for e in self.config[stage]:
                cls = REGISTRY[e["type"]]
                inst = None
                if old_comps:
                    prev = old_comps.get(e["id"])
                    if (prev is not None and prev.type_name == e["type"]
                            and prev.enabled == e["enabled"]
                            and prev.params == cls.validate_params(e["params"])):
                        inst = prev          # unchanged: keep state
                if inst is None:
                    inst = cls(e["id"], e["params"], e["enabled"])
                lst.append(inst)
            self._comps[stage] = lst

    def apply_config(self, cfg):
        """Validate then hot-swap at a frame boundary. Raises ConfigError."""
        norm = normalize_config(cfg)
        with self.lock:
            old = {c.id: c for stage in _STAGES for c in self._comps[stage]}
            self.config = norm
            self._build(old)
            self.save_config()
            self.save_state()
        return norm

    def apply_preset(self, name):
        from presets import get_preset_config
        cfg = get_preset_config(name)
        cfg["preset_name"] = name
        return self.apply_config(cfg)

    def set_confidence(self, conf):
        with self.lock:
            self.config["detector"]["conf"] = _num({"conf": conf}, "conf",
                                                   0.25, 0.05, 0.95)
            self.save_config()

    def attach_hub(self, hub):
        self.hub = hub

    def components(self):
        with self.lock:
            return {stage: list(self._comps[stage]) for stage in _STAGES}

    # ---------------- per-frame ----------------
    def update(self, dets, w, h, t, frame_rgb):
        with self.lock:
            dt = 0.0 if self.last_t is None else min(0.5, max(0.0, t - self.last_t))
            self.last_t = t
            det = self.config["detector"]
            classes = set(det["classes"])
            conf = det["conf"]
            filt = [d for d in dets
                    if d.get("cls") in classes and d.get("score", 0.0) >= conf]
            tracks = self.tracker.update(filt, t, w, h)
            ctx = FrameContext(w, h, t, dt, frame_rgb, filt, tracks)
            for c in self._comps["analyzers"]:
                if c.enabled:
                    c.process(ctx)
            out = frame_rgb.copy()
            for c in self._comps["annotators"]:
                if c.enabled:
                    c.draw(ctx, out)
            console = any(c.enabled and c.type_name == "console"
                          for c in self._comps["sinks"])
            if console and self.hub is not None:
                ok, jpg = cv2.imencode(
                    ".jpg", cv2.cvtColor(out, cv2.COLOR_RGB2BGR),
                    [cv2.IMWRITE_JPEG_QUALITY, 82])
                if ok:
                    ctx.jpeg = jpg.tobytes()
            for c in self._comps["sinks"]:
                if c.enabled:
                    c.process(ctx)
            self.events.extend(ctx.events)
            self.people_now = len(tracks)
            self.frames += 1
            self._fps_n += 1
            if t - self._fps_t >= 2.0:
                self.fps = self._fps_n / (t - self._fps_t)
                self._fps_n = 0
                self._fps_t = t
            self.stream_w, self.stream_h = w, h
            return ctx

    # ---------------- stats ----------------
    def stats(self) -> dict:
        with self.lock:
            comps = []
            in_count = out_count = 0
            zone_ids = set()
            dwell = {}
            heat_max = 0.0
            for stage in _STAGES:
                for c in self._comps[stage]:
                    st = c.stats() if c.enabled else {}
                    comps.append({"id": c.id, "type": c.type_name,
                                  "kind": c.kind, "enabled": c.enabled,
                                  "stats": st})
                    if c.enabled and c.type_name == "line_counter":
                        in_count += st.get("in_count", 0)
                        out_count += st.get("out_count", 0)
                    if c.enabled and c.type_name == "zone_dwell":
                        zone_ids |= set(st.get("inside_ids", []))
                        dwell.update(st.get("dwell_active", {}))
                    if c.enabled and c.type_name == "heatmap":
                        heat_max = max(heat_max, st.get("heat_max_s", 0.0))
            return {
                "in_count": in_count, "out_count": out_count,
                "people_now": self.people_now, "zone_now": len(zone_ids),
                "fps": round(self.fps, 1),
                "uptime_s": round(time.monotonic() - self.started),
                "rss_mb": round(rss_mb()),
                "board_avail_mb": round(board_avail_mb()),
                "frames": self.frames,
                "stream_w": self.stream_w, "stream_h": self.stream_h,
                "dwell_active": dwell, "heat_max_s": round(heat_max, 1),
                "last_err": self.err or "",
                "preset_name": self.config.get("preset_name", ""),
                "components": comps,
            }

    # ---------------- persistence ----------------
    def save_config(self):
        try:
            tmp = os.path.join(self.data_root, "pipeline.json.tmp")
            with open(tmp, "w") as f:
                json.dump(self.config, f)
            os.replace(tmp, os.path.join(self.data_root, "pipeline.json"))
        except Exception as e:
            self.err = f"save_config: {e}"

    def save_state(self):
        try:
            with self.lock:
                states = {}
                for stage in _STAGES:
                    for c in self._comps[stage]:
                        snap = c.state_snapshot()
                        if snap is not None:
                            states[c.id] = {"sig": c.signature(), "data": snap}
                data = {"states": states, "saved_at": time.time()}
            tmp = os.path.join(self.data_root, "pipeline_state.json.tmp")
            with open(tmp, "w") as f:
                json.dump(data, f)
            os.replace(tmp, os.path.join(self.data_root, "pipeline_state.json"))
        except Exception as e:
            self.err = f"save_state: {e}"

    def load_state(self):
        p = os.path.join(self.data_root, "pipeline_state.json")
        if not os.path.exists(p):
            return
        try:
            with open(p) as f:
                d = json.load(f)
            with self.lock:
                for stage in _STAGES:
                    for c in self._comps[stage]:
                        ent = d.get("states", {}).get(c.id)
                        if ent and ent.get("sig") == c.signature():
                            c.state_restore(ent.get("data"))
        except Exception as e:
            self.err = f"load_state: {e}"

    def migrate_legacy(self):
        """One-shot: seed people-flow components from v0.1 state.json."""
        legacy = os.path.join(self.data_root, "state.json")
        if (os.path.exists(os.path.join(self.data_root, "pipeline_state.json"))
                or not os.path.exists(legacy)):
            return
        try:
            with open(legacy) as f:
                d = json.load(f)
            with self.lock:
                for stage in _STAGES:
                    for c in self._comps[stage]:
                        if c.type_name == "line_counter":
                            lc = c.params
                            if (d.get("line", {}).get("a") == lc.get("a")
                                    and d.get("line", {}).get("b") == lc.get("b")
                                    and d.get("line", {}).get("in") == lc.get("in")):
                                c.state_restore({"in": d.get("in", 0),
                                                 "out": d.get("out", 0)})
                        elif c.type_name == "zone_dwell":
                            if d.get("zone") == c.params.get("polygon"):
                                c.state_restore({"dwell_total": d.get("dwell_total", {})})
                        elif c.type_name == "heatmap":
                            if (d.get("zone") == c.params.get("polygon")
                                    and d.get("heat") is not None):
                                c.state_restore({"heat": d["heat"],
                                                 "shape": d.get("heat_shape")})
            self.save_state()
        except Exception as e:
            self.err = f"migrate_legacy: {e}"


def _default_config():
    from presets import get_preset_config
    cfg = get_preset_config("people-flow")
    cfg["preset_name"] = "people-flow"
    return cfg