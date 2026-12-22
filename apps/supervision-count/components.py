"""supervision-count v0.2 -- block components (analyzers + annotators).

Registered into pipeline.REGISTRY via @register. All geometry normalised
[0,1]; semantics carried over from flow_core (v0.1, board-verified):
  * line_counter: kit LineCounter, directed crossings, counts reset on
    geometry change (signature change -> fresh instance);
  * zone_dwell: wall-clock seconds a foot point stays inside the polygon,
    frozen into dwell_total on exit;
  * heatmap: cell-grid accumulation of dwell seconds at the foot cell,
    rescaled (not dropped) on resolution change;
  * speed: 4-point perspective calibration to a metric rectangle
    (refs/speed.py), vertical displacement over a history window -> km/h.

Annotators draw on the RGB uint8 frame in place. Cross-component data
flows through ctx.store:
    zone_ids        set of tids inside any zone
    dwell           {tid: active seconds}
    line:<id>       {"in": n, "out": n}
    heat:<id>       {"grid","shape","mask","cell"}
    speeds          {tid: km/h}
"""
from __future__ import annotations

import time
from collections import deque

import cv2
import numpy as np

from kit.logic.zones import LineCounter, ZoneCounter

from pipeline import (Component, ConfigError, register,
                      _num, _point, _polygon)
from flow_core import DEFAULT_ZONE, rss_mb


def _color(v, default):
    if v is None:
        return list(default)
    if (not isinstance(v, (list, tuple)) or len(v) != 3
            or not all(isinstance(c, int) and not isinstance(c, bool)
                       and 0 <= c <= 255 for c in v)):
        raise ConfigError("color: must be [r,g,b] ints 0..255")
    return [int(c) for c in v]


def _thickness(p, default=2):
    return int(_num(p, "thickness", default, 1, 6))


# --------------------------------------------------------------------------- #
# Analyzers
# --------------------------------------------------------------------------- #
@register
class LineCounterComp(Component):
    kind = "analyzer"
    type_name = "line_counter"

    @classmethod
    def validate_params(cls, p):
        a = _point(p.get("a", [0.88, 0.6]), "line.a")
        b = _point(p.get("b", [0.12, 0.6]), "line.b")
        if a == b:
            raise ConfigError("line: a and b must differ")
        direction = p.get("in", "right")
        if direction not in ("right", "left"):
            raise ConfigError("line.in: must be 'right' or 'left'")
        return {"a": a, "b": b, "in": direction}

    def __init__(self, cid, params, enabled=True):
        super().__init__(cid, params, enabled)
        self._lc = LineCounter(self.params["a"], self.params["b"],
                               self.params["in"] != "left")

    def process(self, ctx):
        for e in self._lc.update(ctx.tracks):
            ctx.events.append({"type": "crossing", "component": self.id,
                               "track_id": e["track_id"], "dir": e["dir"],
                               "t": round(ctx.t, 3)})
        ctx.store["line:" + self.id] = {"in": self._lc.entry_count,
                                       "out": self._lc.exit_count}

    def stats(self):
        return {"in_count": self._lc.entry_count,
                "out_count": self._lc.exit_count}

    def state_snapshot(self):
        return {"in": self._lc.entry_count, "out": self._lc.exit_count}

    def state_restore(self, data):
        try:
            self._lc.entry_count = int(data.get("in", 0))
            self._lc.exit_count = int(data.get("out", 0))
        except Exception:
            pass


@register
class ZoneDwellComp(Component):
    kind = "analyzer"
    type_name = "zone_dwell"

    @classmethod
    def validate_params(cls, p):
        poly = _polygon(p.get("polygon", DEFAULT_ZONE), "zone.polygon")
        return {"polygon": poly}

    def __init__(self, cid, params, enabled=True):
        super().__init__(cid, params, enabled)
        self._zc = ZoneCounter(self.params["polygon"])
        self.dwell = {}
        self.dwell_total = {}
        self.entries = 0
        self.exits = 0
        self._prev = set()

    def process(self, ctx):
        ids = {tr.track_id for tr in self._zc.inside(ctx.tracks)}
        for tr in ctx.tracks:
            tid = tr.track_id
            if tid in ids:
                self.dwell[tid] = self.dwell.get(tid, 0.0) + ctx.dt
                self.dwell_total[tid] = self.dwell_total.get(tid, 0.0) + ctx.dt
        for tid in ids - self._prev:
            self.entries += 1
            ctx.events.append({"type": "zone_enter", "component": self.id,
                               "track_id": tid, "t": round(ctx.t, 3)})
        for tid in self._prev - ids:
            self.exits += 1
            ctx.events.append({"type": "zone_exit", "component": self.id,
                               "track_id": tid,
                               "dwell_s": round(self.dwell_total.get(tid, 0.0), 1),
                               "t": round(ctx.t, 3)})
        for tid in list(self.dwell):
            if tid not in ids:
                self.dwell.pop(tid, None)
        self._prev = ids
        ctx.store.setdefault("zone_ids", set()).update(ids)
        dw = ctx.store.setdefault("dwell", {})
        for tid, v in self.dwell.items():
            dw[tid] = dw.get(tid, 0.0) + v if tid in dw else v

    def stats(self):
        return {"zone_now": len(self._prev),
                "inside_ids": sorted(self._prev),
                "entries": self.entries, "exits": self.exits,
                "dwell_active": {str(k): round(v, 1)
                                 for k, v in self.dwell.items()},
                "dwell_total_max": round(max(self.dwell_total.values(),
                                             default=0.0), 1)}

    def state_snapshot(self):
        return {"dwell_total": {str(k): round(v, 2)
                                for k, v in self.dwell_total.items()}}

    def state_restore(self, data):
        try:
            self.dwell_total = {int(k): float(v) for k, v in
                                (data or {}).get("dwell_total", {}).items()}
        except Exception:
            pass


@register
class HeatmapComp(Component):
    kind = "analyzer"
    type_name = "heatmap"

    @classmethod
    def validate_params(cls, p):
        cell = int(_num(p, "cell", 32, 8, 128))
        poly = p.get("polygon") or []
        if poly:
            poly = _polygon(poly, "heat.polygon")
        return {"cell": cell, "polygon": poly}

    def __init__(self, cid, params, enabled=True):
        super().__init__(cid, params, enabled)
        self.heat = None
        self._shape = None
        self._mask = None
        self._saved_shape = None

    def _ensure(self, w, h):
        if self._shape == (h, w):
            return
        cell = self.params["cell"]
        gh, gw = max(1, h // cell), max(1, w // cell)
        if self.heat is not None and self.heat.shape != (gh, gw):
            self.heat = cv2.resize(self.heat, (gw, gh),
                                   interpolation=cv2.INTER_AREA)
        if self.heat is None or self.heat.shape != (gh, gw):
            self.heat = np.zeros((gh, gw), dtype=np.float32)
        poly = self.params["polygon"]
        if poly:
            pts = np.array([[int(x * w), int(y * h)] for x, y in poly],
                           dtype=np.int32)
            self._mask = np.zeros((h, w), dtype=np.uint8)
            cv2.fillPoly(self._mask, [pts], 255)
        else:
            self._mask = np.full((h, w), 255, dtype=np.uint8)
        self._shape = (h, w)

    def process(self, ctx):
        self._ensure(ctx.w, ctx.h)
        gh, gw = self.heat.shape
        for tr in ctx.tracks:
            fx, fy = tr.foot
            px, py = int(fx * ctx.w), int(fy * ctx.h)
            if not (0 <= px < ctx.w and 0 <= py < ctx.h):
                continue
            if self._mask[py, px] == 0:
                continue
            cx = min(gw - 1, max(0, px * gw // ctx.w))
            cy = min(gh - 1, max(0, py * gh // ctx.h))
            self.heat[cy, cx] += ctx.dt
        ctx.store["heat:" + self.id] = {"grid": self.heat,
                                        "shape": (ctx.h, ctx.w),
                                        "mask": self._mask,
                                        "cell": self.params["cell"]}

    def stats(self):
        m = float(self.heat.max()) if self.heat is not None else 0.0
        return {"heat_max_s": round(m, 1)}

    def state_snapshot(self):
        if self.heat is None:
            return None
        return {"heat": self.heat.tolist(),
                "shape": list(self._shape) if self._shape else None}

    def state_restore(self, data):
        try:
            h = (data or {}).get("heat")
            if h is not None:
                self.heat = np.asarray(h, dtype=np.float32)
                self._shape = None
                sh = data.get("shape")
                self._saved_shape = tuple(sh) if sh and len(sh) == 2 else None
        except Exception:
            pass


@register
class SpeedComp(Component):
    kind = "analyzer"
    type_name = "speed"

    @classmethod
    def validate_params(cls, p):
        pts = _polygon(p.get("points", [[0.25, 0.7], [0.75, 0.7],
                                        [0.9, 0.95], [0.1, 0.95]]),
                       "speed.points", min_pts=4, max_pts=4)
        return {"points": pts,
                "width_m": _num(p, "width_m", 25.0, 0.5, 1000.0),
                "height_m": _num(p, "height_m", 250.0, 0.5, 1000.0),
                "history_s": _num(p, "history_s", 2.0, 0.2, 10.0)}

    def __init__(self, cid, params, enabled=True):
        super().__init__(cid, params, enabled)
        self._M = None
        self._shape = None
        self._hist = {}
        self._last = {}

    def _ensure(self, w, h):
        if self._shape == (h, w) and self._M is not None:
            return
        src = np.array([[x * w, y * h]
                        for x, y in self.params["points"]], dtype=np.float32)
        wm, hm = self.params["width_m"], self.params["height_m"]
        dst = np.array([[0, 0], [wm, 0], [wm, hm], [0, hm]],
                       dtype=np.float32)
        self._M = cv2.getPerspectiveTransform(src, dst)
        self._shape = (h, w)

    def process(self, ctx):
        self._ensure(ctx.w, ctx.h)
        win = self.params["history_s"]
        min_span = min(0.5, win)
        speeds = ctx.store.setdefault("speeds", {})
        live = set()
        for tr in ctx.tracks:
            tid = tr.track_id
            live.add(tid)
            v = self._M @ np.array([tr.foot[0] * ctx.w,
                                    tr.foot[1] * ctx.h, 1.0])
            if abs(v[2]) < 1e-9:
                continue
            y_m = float(v[1] / v[2])
            dq = self._hist.setdefault(tid, deque())
            dq.append((ctx.t, y_m))
            while dq and ctx.t - dq[0][0] > win:
                dq.popleft()
            if len(dq) >= 2 and dq[-1][0] - dq[0][0] >= min_span:
                kmh = abs(dq[-1][1] - dq[0][1]) / (dq[-1][0] - dq[0][0]) * 3.6
                speeds[tid] = round(kmh, 1)
        for tid in list(self._hist):
            if tid not in live:
                self._hist.pop(tid, None)
                speeds.pop(tid, None)
        self._last = dict(speeds)

    def stats(self):
        return {"speeds": {str(k): v for k, v in self._last.items()},
                "max_speed": round(max(self._last.values(), default=0.0), 1)}

    def state_snapshot(self):
        return None


# --------------------------------------------------------------------------- #
# Annotators
# --------------------------------------------------------------------------- #
@register
class GeometryComp(Component):
    kind = "annotator"
    type_name = "geometry"

    @classmethod
    def validate_params(cls, p):
        lines = p.get("lines") or []
        polys = p.get("polygons") or []
        if not isinstance(lines, list) or len(lines) > 8:
            raise ConfigError("geometry.lines: list, max 8")
        if not isinstance(polys, list) or len(polys) > 8:
            raise ConfigError("geometry.polygons: list, max 8")
        nl = []
        for i, ln in enumerate(lines):
            if not isinstance(ln, dict):
                raise ConfigError(f"geometry.lines[{i}]: object required")
            nl.append({"a": _point(ln.get("a"), f"lines[{i}].a"),
                       "b": _point(ln.get("b"), f"lines[{i}].b"),
                       "color": _color(ln.get("color"), [0, 220, 255]),
                       "thickness": _thickness(ln)})
        np_ = []
        for i, pg in enumerate(polys):
            if not isinstance(pg, dict):
                raise ConfigError(f"geometry.polygons[{i}]: object required")
            np_.append({"points": _polygon(pg.get("points"),
                                           f"polygons[{i}].points"),
                        "color": _color(pg.get("color"), [255, 200, 0]),
                        "thickness": _thickness(pg)})
        return {"lines": nl, "polygons": np_}

    def draw(self, ctx, img):
        w, h = ctx.w, ctx.h
        for ln in self.params["lines"]:
            p1 = (int(ln["a"][0] * w), int(ln["a"][1] * h))
            p2 = (int(ln["b"][0] * w), int(ln["b"][1] * h))
            cv2.line(img, p1, p2, tuple(ln["color"]), ln["thickness"])
        for pg in self.params["polygons"]:
            pts = np.array([[int(x * w), int(y * h)]
                            for x, y in pg["points"]], dtype=np.int32)
            cv2.polylines(img, [pts], True, tuple(pg["color"]),
                          pg["thickness"])


@register
class BoxesComp(Component):
    kind = "annotator"
    type_name = "boxes"

    @classmethod
    def validate_params(cls, p):
        return {"color": _color(p.get("color"), [0, 220, 0]),
                "color_inside": _color(p.get("color_inside"), [255, 140, 0]),
                "thickness": _thickness(p)}

    def draw(self, ctx, img):
        w, h = ctx.w, ctx.h
        inside = ctx.store.get("zone_ids", set())
        for tr in ctx.tracks:
            x1 = int((tr.cx - tr.w / 2) * w)
            y1 = int((tr.cy - tr.h / 2) * h)
            x2 = int((tr.cx + tr.w / 2) * w)
            y2 = int((tr.cy + tr.h / 2) * h)
            c = (self.params["color_inside"] if tr.track_id in inside
                 else self.params["color"])
            cv2.rectangle(img, (x1, y1), (x2, y2), tuple(c),
                          self.params["thickness"])


@register
class LabelsComp(Component):
    kind = "annotator"
    type_name = "labels"

    @classmethod
    def validate_params(cls, p):
        inc = p.get("include_dwell", True)
        if not isinstance(inc, bool):
            raise ConfigError("labels.include_dwell must be boolean")
        return {"color": _color(p.get("color"), [255, 255, 255]),
                "include_dwell": inc}

    def draw(self, ctx, img):
        w, h = ctx.w, ctx.h
        dwell = ctx.store.get("dwell", {})
        speeds = ctx.store.get("speeds", {})
        for tr in ctx.tracks:
            tid = tr.track_id
            x1 = int((tr.cx - tr.w / 2) * w)
            y1 = int((tr.cy - tr.h / 2) * h)
            label = f"#{tid}"
            if self.params["include_dwell"] and tid in dwell:
                label += f" {dwell[tid]:.0f}s"
            if tid in speeds:
                label += f" {speeds[tid]:.0f}km/h"
            cv2.putText(img, label, (x1, max(16, y1 - 6)),
                        cv2.FONT_HERSHEY_SIMPLEX, 0.55,
                        tuple(self.params["color"]), 2)


@register
class TracesComp(Component):
    kind = "annotator"
    type_name = "traces"

    @classmethod
    def validate_params(cls, p):
        return {"length": int(_num(p, "length", 30, 5, 120)),
                "color": _color(p.get("color"), [0, 220, 255]),
                "thickness": _thickness(p)}

    def __init__(self, cid, params, enabled=True):
        super().__init__(cid, params, enabled)
        self._pts = {}
        self._seen = {}

    def draw(self, ctx, img):
        w, h = ctx.w, ctx.h
        live = set()
        for tr in ctx.tracks:
            tid = tr.track_id
            live.add(tid)
            self._seen[tid] = ctx.t
            dq = self._pts.setdefault(tid, deque(
                maxlen=self.params["length"]))
            dq.append((int(tr.foot[0] * w), int(tr.foot[1] * h)))
            if len(dq) >= 2:
                cv2.polylines(img, [np.array(dq, dtype=np.int32)], False,
                              tuple(self.params["color"]),
                              self.params["thickness"])
        for tid in list(self._pts):
            if tid not in live and ctx.t - self._seen.get(tid, 0) > 2.0:
                self._pts.pop(tid, None)
                self._seen.pop(tid, None)


@register
class HeatOverlayComp(Component):
    kind = "annotator"
    type_name = "heat_overlay"

    @classmethod
    def validate_params(cls, p):
        return {"opacity": _num(p, "opacity", 0.55, 0.1, 0.9)}

    def draw(self, ctx, img):
        op = self.params["opacity"]
        for key, art in ctx.store.items():
            if not key.startswith("heat:"):
                continue
            grid = art.get("grid")
            if grid is None or grid.max() <= 0:
                continue
            w, h = ctx.w, ctx.h
            norm = np.log1p(grid) / max(1e-6, np.log1p(grid.max()))
            small = (norm * 255).astype(np.uint8)
            big = cv2.resize(small, (w, h), interpolation=cv2.INTER_LINEAR)
            color = cv2.applyColorMap(big, cv2.COLORMAP_JET)
            color = cv2.cvtColor(color, cv2.COLOR_BGR2RGB)
            mask = big > 8
            art_mask = art.get("mask")
            if art_mask is not None and art_mask.shape == (h, w):
                mask &= art_mask > 0
            img[mask] = (op * color[mask]
                         + (1.0 - op) * img[mask]).astype(np.uint8)


@register
class HudComp(Component):
    kind = "annotator"
    type_name = "hud"

    @classmethod
    def validate_params(cls, p):
        prefix = p.get("prefix", "")
        if not isinstance(prefix, str) or len(prefix) > 24:
            raise ConfigError("hud.prefix: string, max 24 chars")
        return {"prefix": prefix}

    def __init__(self, cid, params, enabled=True):
        super().__init__(cid, params, enabled)
        self._fps = 0.0

    def draw(self, ctx, img):
        if ctx.dt > 0:
            inst = 1.0 / ctx.dt
            self._fps = inst if self._fps == 0 else (
                0.9 * self._fps + 0.1 * inst)
        tin = tout = 0
        for key, v in ctx.store.items():
            if key.startswith("line:"):
                tin += v.get("in", 0)
                tout += v.get("out", 0)
        prefix = self.params["prefix"]
        text = (f"{prefix + ' | ' if prefix else ''}FPS {self._fps:.1f}  "
                f"people {len(ctx.tracks)}  IN {tin} OUT {tout}  "
                f"{ctx.w}x{ctx.h}  RSS {rss_mb():.0f}MB")
        cv2.rectangle(img, (0, 0), (min(img.shape[1], 560), 30),
                      (0, 0, 0), -1)
        cv2.putText(img, text, (8, 21), cv2.FONT_HERSHEY_SIMPLEX, 0.55,
                    (255, 255, 255), 1)
