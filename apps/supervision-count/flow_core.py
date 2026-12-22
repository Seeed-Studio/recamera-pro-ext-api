"""supervision-count analytics core (kit-native, no third-party wheels).

Tracking + directed line counting + zone dwell + heatmap accumulation +
state persistence, built on the official kit.logic primitives (the same
Tracker / LineCounter / ZoneCounter used by retail-vision).

Semantics carried over from the supervision-demo sidecar (2026-12-22):
  * line default a=(0.88,0.6) -> b=(0.12,0.6) with in="right": a DOWNWARD
    crossing counts as IN (entering the monitored zone below the line);
  * dwell = wall-clock seconds a track's foot point stays inside the zone
    (motion-independent, unlike retail's stationary-state Dwell machine);
  * heatmap = 32px grid accumulating dwell seconds at the foot cell,
    log-normalized JET overlay clipped to the zone polygon;
  * state.json persisted every 30s + on shutdown, restored on startup.

Geometry changes (line/zone hot-reload) intentionally reset counters, dwell
and heat: accumulated crossings refer to the OLD geometry (same policy as
retail-vision). A frame-size change rescales the heat grid instead of
dropping it.
"""
from __future__ import annotations

import json
import os
import threading
import time

import cv2
import numpy as np

from kit.logic.tracker import Tracker, TrackerConfig
from kit.logic.zones import LineCounter, ZoneCounter

DEFAULT_LINE = {"a": [0.88, 0.6], "b": [0.12, 0.6], "in": "right"}
DEFAULT_ZONE = [[0.1, 0.62], [0.9, 0.62], [0.9, 0.98], [0.1, 0.98]]
HEAT_CELL = 32


def rss_mb() -> float:
    try:
        with open("/proc/self/status") as f:
            for line in f:
                if line.startswith("VmRSS"):
                    return int(line.split()[1]) / 1024.0
    except Exception:
        pass
    return -1.0


def board_avail_mb() -> float:
    try:
        with open("/proc/meminfo") as f:
            for line in f:
                if line.startswith("MemAvailable"):
                    return int(line.split()[1]) / 1024.0
    except Exception:
        pass
    return -1.0


class FlowCore:
    """Cross-frame analytics state. Thread-safe: the frame loop updates,
    HTTP handler threads read stats / the latest annotated JPEG."""

    def __init__(self, data_root: str, line=None, zone=None):
        self.lock = threading.Lock()
        self.data_root = data_root
        os.makedirs(data_root, exist_ok=True)
        self.line_cfg = dict(line or DEFAULT_LINE)
        self.zone_cfg = [list(p) for p in (zone or DEFAULT_ZONE)]
        self.tracker = Tracker(TrackerConfig())
        self._build_geometry()
        self.dwell: dict[int, float] = {}
        self.dwell_total: dict[int, float] = {}
        self.heat = None            # float32 (gh, gw)
        self._shape = None          # (H, W) the heat grid was built for
        self._zone_mask = None
        self.frames = 0
        self.fps = 0.0
        self._fps_n = 0
        self._fps_t = time.monotonic()
        self.started = time.monotonic()
        self.last_t = None
        self.people_now = 0
        self.zone_now = 0
        self.err = None
        self.stream_w = 0
        self.stream_h = 0

    # ---------------- geometry ----------------
    def _build_geometry(self):
        lc = self.line_cfg
        ab_in = str(lc.get("in", "right")).lower() != "left"
        self.line = LineCounter(lc["a"], lc["b"], ab_in)
        self.zone = ZoneCounter(self.zone_cfg)

    def set_geometry(self, line, zone):
        """Hot-reload line/zone: fresh counters (old geometry's crossings are
        meaningless under the new one). Called at a frame boundary."""
        with self.lock:
            self.line_cfg = dict(line or DEFAULT_LINE)
            self.zone_cfg = [list(p) for p in (zone or DEFAULT_ZONE)]
            self._build_geometry()
            self.dwell.clear()
            self.dwell_total.clear()
            self.heat = None
            self._shape = None
            self._zone_mask = None
            self.tracker = Tracker(TrackerConfig())
        self.save_state()

    def _ensure_shape(self, w: int, h: int):
        if self._shape == (h, w):
            return
        gh = max(1, h // HEAT_CELL)
        gw = max(1, w // HEAT_CELL)
        if self.heat is not None and self.heat.shape != (gh, gw):
            # resolution changed: rescale accumulated heat, keep the pattern
            self.heat = cv2.resize(self.heat, (gw, gh),
                                   interpolation=cv2.INTER_AREA)
        if self.heat is None or self.heat.shape != (gh, gw):
            self.heat = np.zeros((gh, gw), dtype=np.float32)
        poly = np.array([[int(x * w), int(y * h)] for x, y in self.zone_cfg],
                        dtype=np.int32)
        self._zone_poly = poly
        self._zone_mask = np.zeros((h, w), dtype=np.uint8)
        cv2.fillPoly(self._zone_mask, [poly], 255)
        self._shape = (h, w)
        self.stream_w, self.stream_h = w, h

    # ---------------- per-frame update ----------------
    def update(self, persons, w: int, h: int, t: float):
        """persons: [{"box":[x1,y1,x2,y2] px, "score":float}] (class person).
        Returns (tracks, in_zone_ids)."""
        with self.lock:
            self._ensure_shape(w, h)
            dt = 0.0 if self.last_t is None else min(0.5, max(0.0, t - self.last_t))
            self.last_t = t
            tracks = self.tracker.update(persons, t, w, h)
            self.line.update(tracks)
            in_zone_ids = {tr.track_id for tr in self.zone.inside(tracks)}
            gh, gw = self.heat.shape
            for tr in tracks:
                tid = tr.track_id
                if tid in in_zone_ids:
                    self.dwell[tid] = self.dwell.get(tid, 0.0) + dt
                    self.dwell_total[tid] = self.dwell_total.get(tid, 0.0) + dt
                    fx = min(gw - 1, max(0, int(tr.foot[0] * w // HEAT_CELL)))
                    fy = min(gh - 1, max(0, int(tr.foot[1] * h // HEAT_CELL)))
                    self.heat[fy, fx] += dt
            live = in_zone_ids
            for tid in list(self.dwell):
                if tid not in live:
                    self.dwell.pop(tid, None)
            self.people_now = len(tracks)
            self.zone_now = len(in_zone_ids)
            self.frames += 1
            self._fps_n += 1
            if t - self._fps_t >= 2.0:
                self.fps = self._fps_n / (t - self._fps_t)
                self._fps_n = 0
                self._fps_t = t
            return tracks, in_zone_ids

    # ---------------- drawing (RGB frames) ----------------
    def draw(self, frame_rgb, tracks, in_zone_ids):
        with self.lock:
            out = frame_rgb.copy()
            h, w = out.shape[:2]
            if self._shape != (h, w):
                return out
            # heatmap (smooth, log-normalized, clipped to zone)
            if self.heat is not None and self.heat.max() > 0:
                norm = np.log1p(self.heat) / max(1e-6, np.log1p(self.heat.max()))
                small = (norm * 255).astype(np.uint8)
                big = cv2.resize(small, (w, h), interpolation=cv2.INTER_LINEAR)
                color = cv2.applyColorMap(big, cv2.COLORMAP_JET)  # BGR codes
                color = cv2.cvtColor(color, cv2.COLOR_BGR2RGB)
                mask = (big > 8) & (self._zone_mask > 0)
                out[mask] = (0.55 * color[mask] + 0.45 * out[mask]).astype(np.uint8)
            # zone + line
            cv2.polylines(out, [self._zone_poly], True, (255, 200, 0), 2)
            ln = self.line_cfg
            p1 = (int(ln["a"][0] * w), int(ln["a"][1] * h))
            p2 = (int(ln["b"][0] * w), int(ln["b"][1] * h))
            cv2.line(out, p1, p2, (0, 220, 255), 2)
            mid = ((p1[0] + p2[0]) // 2, (p1[1] + p2[1]) // 2)
            cv2.putText(out, f"IN {self.line.entry_count}  |  OUT {self.line.exit_count}",
                        (max(4, mid[0] - 110), max(16, mid[1] - 10)),
                        cv2.FONT_HERSHEY_SIMPLEX, 0.7, (0, 220, 255), 2)
            for tr in tracks:
                x1 = int((tr.cx - tr.w / 2) * w)
                y1 = int((tr.cy - tr.h / 2) * h)
                x2 = int((tr.cx + tr.w / 2) * w)
                y2 = int((tr.cy + tr.h / 2) * h)
                inside = tr.track_id in in_zone_ids
                c = (255, 140, 0) if inside else (0, 220, 0)
                cv2.rectangle(out, (x1, y1), (x2, y2), c, 2)
                label = f"#{tr.track_id}"
                if inside:
                    label += f" {self.dwell.get(tr.track_id, 0):.0f}s"
                cv2.putText(out, label, (x1, max(16, y1 - 6)),
                            cv2.FONT_HERSHEY_SIMPLEX, 0.55, c, 2)
            hud = (f"FPS {self.fps:.1f}  people {self.people_now}  "
                   f"{w}x{h}  RSS {rss_mb():.0f}MB")
            cv2.rectangle(out, (0, 0), (430, 30), (0, 0, 0), -1)
            cv2.putText(out, hud, (8, 21), cv2.FONT_HERSHEY_SIMPLEX, 0.6,
                        (255, 255, 255), 1)
            return out

    # ---------------- stats / persistence ----------------
    def stats(self) -> dict:
        with self.lock:
            return {
                "in_count": self.line.entry_count,
                "out_count": self.line.exit_count,
                "people_now": self.people_now,
                "zone_now": self.zone_now,
                "fps": round(self.fps, 1),
                "uptime_s": round(time.monotonic() - self.started),
                "rss_mb": round(rss_mb()),
                "board_avail_mb": round(board_avail_mb()),
                "frames": self.frames,
                "stream_w": self.stream_w,
                "stream_h": self.stream_h,
                "dwell_active": {str(k): round(v, 1) for k, v in self.dwell.items()},
                "heat_max_s": round(float(self.heat.max()), 1) if self.heat is not None else 0,
                "last_err": self.err or "",
            }

    def save_state(self):
        try:
            with self.lock:
                data = {
                    "in": self.line.entry_count,
                    "out": self.line.exit_count,
                    "heat": self.heat.tolist() if self.heat is not None else None,
                    "heat_shape": list(self._shape) if self._shape else None,
                    "dwell_total": {str(k): round(v, 2) for k, v in self.dwell_total.items()},
                    "line": self.line_cfg,
                    "zone": self.zone_cfg,
                    "saved_at": time.time(),
                }
            tmp = os.path.join(self.data_root, "state.json.tmp")
            with open(tmp, "w") as f:
                json.dump(data, f)
            os.replace(tmp, os.path.join(self.data_root, "state.json"))
        except Exception as e:
            self.err = f"save_state: {e}"

    def load_state(self):
        p = os.path.join(self.data_root, "state.json")
        if not os.path.exists(p):
            return
        try:
            with open(p) as f:
                d = json.load(f)
            # geometry must match, otherwise the stored counts are meaningless
            if d.get("line") != self.line_cfg or d.get("zone") != self.zone_cfg:
                return
            with self.lock:
                self.line.entry_count = int(d.get("in", 0))
                self.line.exit_count = int(d.get("out", 0))
                self.dwell_total = {int(k): float(v)
                                    for k, v in d.get("dwell_total", {}).items()}
                h = d.get("heat")
                if h is not None:
                    self.heat = np.asarray(h, dtype=np.float32)
                    sh = d.get("heat_shape")
                    self._shape = None  # force mask rebuild at the saved size
                    if sh and len(sh) == 2:
                        self._ensure_shape(int(sh[1]), int(sh[0]))
        except Exception as e:
            self.err = f"load_state: {e}"
