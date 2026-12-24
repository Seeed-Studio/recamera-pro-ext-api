"""BlazePose overlay using canonical Result Hub v2 primitives.

Coordinates are original-frame pixels. Unmarked valid_points retains the
analyzer's COCO-17 contract; render_points is explicitly BlazePose-33.
Grade bands (90/80/70) are display policy, not outcome grades.
"""
from __future__ import annotations
import math
from typing import Mapping

try:
    from kit.geometry import MAX_LABEL_CHARS
except ImportError:
    MAX_LABEL_CHARS = 128


class Shapes:
    """Collects drawing primitives as plain dicts.

    kit validates every primitive when the frame is emitted. Its own builder would validate each one two more
    times while drawing, which costs about 20 ms per frame on RV1126B.
    """

    def __init__(self):
        self._items = []

    def _add(self, kind, points, **kwargs):
        item = {"type": kind, "points": [[float(x), float(y)] for x, y in points]}
        style = dict(kwargs.pop("style", {}) or {})
        for key in ("color", "line_width", "point_radius", "fill", "fill_color", "opacity"):
            if key in kwargs:
                style[key] = kwargs.pop(key)
        for key, value in style.items():
            if key in ("color", "fill_color"):
                style[key] = value.lower()
            elif key != "fill":
                style[key] = float(value)
        item.update(kwargs)
        if style:
            item["style"] = style
        self._items.append(item)
        return self

    def point(self, x, y, **kwargs):
        return self._add("point", [(x, y)], **kwargs)

    def line(self, a, b, **kwargs):
        return self._add("line", [a, b], **kwargs)

    def polyline(self, points, **kwargs):
        return self._add("polyline", points, **kwargs)

    def polygon(self, points, **kwargs):
        return self._add("polygon", points, **kwargs)

    def build(self):
        return list(self._items)

    def __len__(self):
        return len(self._items)

    def __iter__(self):
        return iter(self._items)

    def __getitem__(self, index):
        return self._items[index]


CYAN, GREEN, RED = "#00e5ff", "#00e676", "#ff1744"
SLATE, SKY, AMBER = "#94a3b8", "#38bdf8", "#fbbf24"
PHASE_COLORS = {"READY": SLATE, "FLEXING": SKY, "EXTENDING": SKY,
                "HOLDING": AMBER, "RETURNING": GREEN}


def _number(value):
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    return float(value) if math.isfinite(value) else None


def _value(obj, key, default=None):
    return obj.get(key, default) if isinstance(obj, Mapping) else getattr(obj, key, default)


def _fmt(value):
    number = _number(value)
    return f"{number:.1f}°" if number is not None else "--"


class RehabGeometryRenderer:
    # One polyline per body part: the App Center validates every primitive again on its single process, so the
    # number of primitives limits the frame rate on reCamera Pro.
    LIMBS = {
        "shoulders": (11, 12), "hips": (23, 24), "trunk-l": (11, 23), "trunk-r": (12, 24),
        "arm-l": (11, 13, 15), "arm-r": (12, 14, 16), "leg-l": (23, 25, 27), "leg-r": (24, 26, 28),
        "foot-l": (27, 29, 31, 27), "foot-r": (28, 30, 32, 28),
        "face": (7, 3, 2, 1, 0, 4, 5, 6, 8), "mouth": (9, 10),
        "hand-l": (21, 15, 17, 19, 15), "hand-r": (22, 16, 18, 20, 16),
    }
    JOINTS = (11, 12, 13, 14, 15, 16, 23, 24, 25, 26, 27, 28)
    COCO_TO_BLAZE = dict(enumerate((0, 2, 5, 7, 8, 11, 12, 13, 14, 15, 16, 23, 24, 25, 26, 27, 28)))
    MAX_PRIMITIVES = 128

    @staticmethod
    def phase_key(phase, exercise):
        phase = str(phase).lower()
        if phase in ("holding", "peak", "peak_hold", "bottom", "inflection"):
            return "HOLDING"
        if phase in ("returning", "lowering", "ascent"):
            return "RETURNING"
        if phase == "extending":
            return "RETURNING" if "curl" in exercise else "EXTENDING"
        if phase in ("flexing", "descent", "abducting"):
            return "FLEXING"
        return "READY"

    def _points(self, result, w, h):
        canonical = isinstance(result.get("render_points"), Mapping)
        raw = result.get("render_points") if canonical else result.get("valid_points", {})
        if not isinstance(raw, Mapping):
            return {}
        blaze = canonical or result.get("topology") == "blazepose33"
        points = {}
        for key, point in raw.items():
            try:
                index = int(key)
                index = index if blaze else self.COCO_TO_BLAZE.get(index, index if 29 <= index <= 32 else -1)
                x, y = float(point[0]), float(point[1])
            except (TypeError, ValueError, IndexError, KeyError, OverflowError):
                continue
            if 0 <= index <= 32 and math.isfinite(x) and math.isfinite(y) and 0 <= x <= w and 0 <= y <= h:
                points[index] = (x, y)
        return points

    @staticmethod
    def _warning_limbs(comps):
        def active(*names):
            return any(comps.get(name) is True for name in names)

        limbs = set()
        if active("shoulder_shrug"):
            limbs.add("shoulders")
        if active("trunk_lean", "lateral_trunk_lean", "excessive_trunk_lean", "backward_trunk_lean", "trunk_recline"):
            limbs.update(("trunk-l", "trunk-r"))
        # Tracker flags are aggregate: mark both sides rather than inventing laterality.
        if active("knee_valgus", "incomplete_extension", "asymmetric_loading"):
            limbs.update(("leg-l", "leg-r"))
        if active("elbow_flare"):
            limbs.update(("arm-l", "arm-r"))
        if active("heel_lift"):
            limbs.update(("foot-l", "foot-r"))
        return limbs

    def _skeleton(self, g, points, warning_limbs):
        def color(index, warning):
            if warning:
                return RED
            return GREEN if index >= 23 else CYAN

        warning_points = {i for name in warning_limbs for i in self.LIMBS[name]}
        for name, chain in self.LIMBS.items():
            warning = name in warning_limbs
            style = {"color": color(min(chain), warning), "line_width": 6 if warning else 3}
            runs = [[]]
            for index in chain:   # a hidden point splits the limb
                if index in points:
                    runs[-1].append(points[index])
                else:
                    runs.append([])
            for part, run in enumerate(run for run in runs if len(run) > 1):
                g.polyline(run, id=f"limb-{name}" + (f"-{part}" if part else ""), **style)
        for index in self.JOINTS:
            if index in points:
                warning = index in warning_points
                g.point(*points[index], id=f"kpt-{index}", point_radius=5 if warning else 3.5,
                        color=color(index, warning))

    def render(self, analysis_result, frame_size=(1280, 720),
               exercise_name="Shoulder Abduction", exercise_result=None):
        g = Shapes()
        try:
            w, h = float(frame_size[0]), float(frame_size[1])
        except (TypeError, ValueError, IndexError, OverflowError):
            return g
        if not (math.isfinite(w) and math.isfinite(h) and w > 0 and h > 0):
            return g
        ex = exercise_result if exercise_result is not None else analysis_result.get("exercise_result")
        comps = _value(ex, "compensations", {}) if ex is not None else analysis_result.get("compensations", {})
        comps = comps if isinstance(comps, Mapping) else {}
        points = self._points(analysis_result, w, h)
        self._skeleton(g, points, self._warning_limbs(comps))
        self._arcs(g, points, w, h, str(exercise_name).lower(), ex)
        self._panel(g, w, h, analysis_result, exercise_name, ex, comps)
        return g

    def _arcs(self, g, points, w, h, exercise, ex):
        metrics = _value(ex, "metrics", {}) or {}
        # Gates mirror exercises/{curl,squat,shoulder}.py state machines.
        # Knee extension and shoulder abduction publish their configurable targets in result.metrics.
        if "curl" in exercise:
            triples, target, comparator = ((11, 13, 15), (12, 14, 16)), 75., "<"
        elif "squat" in exercise and metrics.get("view_deg") is not None:
            return  # the knee angle was measured in 3D; the image angle would contradict it
        elif "squat" in exercise:
            triples, target, comparator = ((23, 25, 27), (24, 26, 28)), 100., "≤"
        elif "extension" in exercise:
            triples, target, comparator = ((23, 25, 27), (24, 26, 28)), _number(metrics.get("target_extension_deg")), "≥"
        elif "abduction" in exercise:
            triples, target, comparator = ((23, 11, 13), (24, 12, 14)), _number(metrics.get("peak_threshold_deg")), "≥"
        else:
            return
        for side, (a, center, b) in zip(("L", "R"), triples):
            if not all(i in points for i in (a, center, b)):
                continue
            x, y = points[center]
            ux, uy = points[a][0] - x, points[a][1] - y
            vx, vy = points[b][0] - x, points[b][1] - y
            length = min(math.hypot(ux, uy), math.hypot(vx, vy))
            radius = min(28., length * .3, x, y, w - x, h - y)
            if radius < 3 or length < 1e-6:
                continue
            start = math.atan2(uy, ux)
            delta = (math.atan2(vy, vx) - start + math.pi) % math.tau - math.pi
            current = abs(math.degrees(delta))
            prefix = f"rom-{side.lower()}"
            arc = [(x + radius * math.cos(start + delta * i / 16),
                    y + radius * math.sin(start + delta * i / 16)) for i in range(17)]
            if current > .1:
                g.polygon([(x, y)] + arc, id=prefix + "-sector", color=CYAN,
                          fill=True, fill_color=CYAN, opacity=.12, line_width=.5)
                g.polyline(arc, id=prefix + "-current", color=CYAN, line_width=2.5)
            target_text = "--"
            if target is not None and 0 <= target <= 180:
                end = start + math.copysign(math.radians(target), delta)
                g.line((x + radius * .7 * math.cos(end), y + radius * .7 * math.sin(end)),
                       (x + radius * math.cos(end), y + radius * math.sin(end)),
                       id=prefix + "-target", color=AMBER, line_width=3)
                target_text = f"{comparator}{target:g}°"
            label = f"{side} {current:.0f}° / target {target_text}"
            g.point(min(w, x + radius + 4), y, id=prefix + "-label",
                    label=label, color="#ffffff", point_radius=.5)

    def _panel(self, g, w, h, result, name, ex, comps):
        status = str(_value(ex, "status", result.get("status", "UNKNOWN")))
        valid = _value(ex, "valid", status not in ("INVALID", "UNKNOWN")) is True
        invalid, unknown = not valid or status == "INVALID", status == "UNKNOWN"
        score = _number(_value(ex, "score"))
        score = score if valid and not unknown and score is not None and 0 <= score <= 100 else None
        phase = str(_value(ex, "phase", "initial"))
        key = self.phase_key(phase, str(name).lower())
        reps = _number(_value(ex, "reps", 0))
        reps = max(0, int(reps)) if reps is not None else 0
        active = [str(k).replace("_", " ") for k, v in comps.items() if v is True]
        if status == "INVALID" or (invalid and not unknown):
            status_label, status_color = "Status: [!] OCCLUDED / INVALID", AMBER
        elif unknown:
            status_label, status_color = "Status: UNKNOWN / INCOMPLETE", AMBER
        else:
            status_label, status_color = f"Status: {status}", RED if active else GREEN
        if status == "COUNTING":
            comp_label, comp_color = "Comps: REPS ONLY, NO FORM CHECK", SLATE
        elif active:
            comp_label, comp_color = "Comps: " + ", ".join(active), RED
        elif invalid or unknown or not comps or any(v is None for v in comps.values()):
            comp_label, comp_color = "Comps: UNKNOWN / INCOMPLETE", AMBER
        else:
            comp_label, comp_color = "Comps: NONE (NORMAL)", GREEN
        if score is None:
            score_label = f"Score: -- ({status})" if status in ("INVALID", "UNKNOWN") else "Score: --"
            score_color = SLATE
        else:
            grade = "A" if score >= 90 else "B" if score >= 80 else "C" if score >= 70 else "D"
            score_label = f"Score: {score:.0f} / {grade}"
            score_color = GREEN if score >= 80 else AMBER if score >= 70 else RED
        telemetry = result.get("telemetry") or {}
        def metric(key):
            value = _number(telemetry.get(key)) if isinstance(telemetry, Mapping) else None
            return f"{value:.1f}" if value is not None and value >= 0 else "—"
        clean_name = str(name or "Rehabilitation").replace("_", " ").title()
        ex_label = "Exercise: " + clean_name
        if len(ex_label) > MAX_LABEL_CHARS:
            ex_label = ex_label[:max(0, MAX_LABEL_CHARS - 3)] + "..."
        lines = [
            ("panel-line-0", ex_label, "#ffffff"),
            ("hud-status", status_label, status_color),
            ("hud-phase", f"Phase: {phase.upper()} | Reps: {reps} · {key}", PHASE_COLORS[key]),
            ("hud-rom", f"ROM: {_fmt(_value(ex, 'current_rom_deg'))} (Peak: {_fmt(_value(ex, 'peak_rom_deg'))})", CYAN),
            ("hud-score", score_label, score_color),
            ("hud-alert", comp_label, comp_color),
            ("hud-telemetry", f"Latency {metric('latency_ms')} ms | FPS {metric('fps')} | CPU {metric('cpu_percent')}% | Memory {metric('memory_mb')} MB", SLATE),
        ]
        x1, x2, y1, step = w * .55, w * .98, h * .025, h * .045
        bottom = min(h, y1 + step * 8)
        g.polygon(((x1, y1), (x2, y1), (x2, bottom), (x1, bottom)),
                  id="panel-bg", color="#334155", fill=True, fill_color="#0b1726",
                  opacity=.92, line_width=1)
        for index, (ident, text, color) in enumerate(lines):
            g.point(x1 + w * .01, y1 + step * (index + 1), id=ident,
                    label=text[:MAX_LABEL_CHARS], color=color, point_radius=.5)

    def render_json(self, analysis_result, frame_size=(1280, 720),
                    exercise_name="Shoulder Abduction", exercise_result=None):
        return self.render(analysis_result, frame_size, exercise_name, exercise_result).build()

    def render_osd_lines(self, exercise_result=None, exercise_name="Shoulder Abduction"):
        if exercise_result is None:
            return [f"Exercise: {exercise_name}", "Status: UNKNOWN"]
        ex = exercise_result
        score = _number(_value(ex, "score"))
        return [
            f"Exercise: {str(exercise_name).replace('_', ' ').title()}",
            f"Status: {_value(ex, 'status', 'UNKNOWN')}",
            f"Phase: {str(_value(ex, 'phase', 'unknown')).upper()} | Reps: {_value(ex, 'reps', 0)}",
            f"ROM: {_fmt(_value(ex, 'current_rom_deg'))} (Peak: {_fmt(_value(ex, 'peak_rom_deg'))})",
            f"Score: {score:.0f}" if score is not None else "Score: --",
        ]


__all__ = ["RehabGeometryRenderer"]
