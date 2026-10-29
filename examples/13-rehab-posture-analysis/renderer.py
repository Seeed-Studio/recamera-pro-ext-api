"""Renderer for rehabilitation posture analysis overlay geometry.

Constructs canonical Result Hub v2 geometry[] primitives via kit.geometry.GeometryBuilder.
Visualizes skeleton topology with compensation highlighting and a formatted metrics dashboard.
"""
from __future__ import annotations

import math
from typing import Any, Mapping, Sequence, Tuple

from kit.geometry import GeometryBuilder, MAX_LABEL_CHARS


def _in_bounds(pt: Any, w: float, h: float) -> bool:
    """Return True if point is valid and within [0, w] and [0, h]."""
    if not (isinstance(pt, (tuple, list)) and len(pt) >= 2):
        return False
    try:
        x, y = float(pt[0]), float(pt[1])
    except (TypeError, ValueError):
        return False
    if not (math.isfinite(x) and math.isfinite(y)):
        return False
    return 0.0 <= x <= float(w) and 0.0 <= y <= float(h)


class RehabGeometryRenderer:
    """Renders kinematic skeleton and quantitative metrics onto the video overlay."""

    # Standard COCO-17 connections and base colors
    SKELETON_EDGES = [
        ((0, 1), "#ffffff"), ((0, 2), "#ffffff"),
        ((1, 3), "#ffffff"), ((2, 4), "#ffffff"),
        ((5, 6), "#ffd400"),  # shoulders
        ((5, 11), "#ffd400"), ((6, 12), "#ffd400"), ((11, 12), "#ffd400"),  # torso
        ((5, 7), "#00c8ff"), ((7, 9), "#00c8ff"),    # left arm
        ((6, 8), "#00c8ff"), ((8, 10), "#00c8ff"),   # right arm
        ((11, 13), "#3cff6e"), ((13, 15), "#3cff6e"), # left leg
        ((12, 14), "#ff8a00"), ((14, 16), "#ff8a00"), # right leg
    ]

    def render(self,
               analysis_result: Mapping[str, Any],
               frame_size: Tuple[int, int] = (1280, 720),
               exercise_name: str = "Shoulder Abduction") -> GeometryBuilder:
        """Build GeometryBuilder populated with skeleton and metrics panel.

        Args:
            analysis_result: Dict output from RehabKinematicsAnalyzer.analyze().
            frame_size: (width, height) in pixels.
            exercise_name: Display label for the current rehabilitation exercise.

        Returns:
            GeometryBuilder instance with validated primitives.
        """
        g = GeometryBuilder()
        if frame_size is None or len(frame_size) < 2:
            return g
        try:
            w, h = int(frame_size[0]), int(frame_size[1])
        except (TypeError, ValueError):
            return g
        if w <= 0 or h <= 0:
            return g

        valid_points = analysis_result.get("valid_points", {})
        compensations = analysis_result.get("compensations", {})
        angles = analysis_result.get("angles", {})

        shrug_comp = compensations.get("shoulder_shrug") is True
        trunk_comp = compensations.get("trunk_lean") is True

        # Identify lean direction to highlight the affected side
        leaning_right = False
        if all(k in valid_points for k in (5, 6, 11, 12)):
            s_cx = (valid_points[5][0] + valid_points[6][0]) / 2.0
            p_cx = (valid_points[11][0] + valid_points[12][0]) / 2.0
            leaning_right = (p_cx - s_cx) > 0

        # Draw skeleton limbs with out-of-bounds filtering
        for edge_idx, ((a, b), def_color) in enumerate(self.SKELETON_EDGES):
            if a in valid_points and b in valid_points:
                raw_a = valid_points[a]
                raw_b = valid_points[b]
                if not (_in_bounds(raw_a, w, h) and _in_bounds(raw_b, w, h)):
                    continue
                pt_a = (float(raw_a[0]), float(raw_a[1]))
                pt_b = (float(raw_b[0]), float(raw_b[1]))

                color = def_color
                width = 3.0
                is_comp = False

                # Highlight shrugged shoulders
                if (a, b) == (5, 6) and shrug_comp:
                    is_comp = True
                # Highlight trunk lean compensation
                elif trunk_comp:
                    if (a, b) in ((5, 11), (6, 12)):
                        is_comp = True
                    elif leaning_right and (a, b) in ((6, 8), (8, 10)):
                        is_comp = True
                    elif not leaning_right and (a, b) in ((5, 7), (7, 9)):
                        is_comp = True
                    else:
                        # Fallback highlight on arms if abduction is underway
                        l_abd = angles.get("left_shoulder_abduction_deg") or 0.0
                        r_abd = angles.get("right_shoulder_abduction_deg") or 0.0
                        if l_abd > 30.0 and (a, b) in ((5, 7), (7, 9)):
                            is_comp = True
                        elif r_abd > 30.0 and (a, b) in ((6, 8), (8, 10)):
                            is_comp = True

                if is_comp:
                    color = "#ff3333"
                    width = 6.0

                g.line(pt_a, pt_b, id=f"limb-{edge_idx}", color=color, line_width=width)

        # Draw keypoints with out-of-bounds filtering
        for idx, pt in valid_points.items():
            if not _in_bounds(pt, w, h):
                continue
            cx, cy = float(pt[0]), float(pt[1])
            pt_color = "#00e5ff"
            pt_radius = 4.0
            if shrug_comp and idx in (5, 6):
                pt_color = "#ff3333"
                pt_radius = 5.0
            elif trunk_comp and idx in (5, 6, 7, 8, 9, 10, 11, 12):
                pt_color = "#ff3333"
                pt_radius = 5.0

            g.point(cx, cy, id=f"kpt-{idx}", color=pt_color, point_radius=pt_radius)

        # Draw top-right metrics panel
        self._draw_panel(g, w, h, analysis_result, exercise_name)

        return g

    def _draw_panel(self, g: GeometryBuilder, w: int, h: int,
                    analysis_result: Mapping[str, Any], exercise_name: str) -> None:
        """Draw top-right semi-transparent HUD dashboard with quantified posture metrics."""
        angles = analysis_result.get("angles", {})
        compensations = analysis_result.get("compensations", {})
        status = analysis_result.get("status", "NORMAL")

        x1 = max(0.0, min(0.58 * w, float(w)))
        y1 = max(0.0, min(0.04 * h, float(h)))
        x2 = max(0.0, min(0.98 * w, float(w)))

        if status == "COMPENSATION DETECTED":
            status_text = "Status: COMPENSATION DETECTED"
            status_color = "#ff3333"
        elif status == "NORMAL":
            status_text = "Status: NORMAL"
            status_color = "#00ff66"
        else:
            status_text = "Status: UNKNOWN"
            status_color = "#ffaa00"

        def _fmt(val: Any) -> str:
            if val is not None and isinstance(val, (int, float)) and math.isfinite(val):
                return f"{float(val):.1f}°"
            return "--"

        l_abd = _fmt(angles.get("left_shoulder_abduction_deg"))
        r_abd = _fmt(angles.get("right_shoulder_abduction_deg"))
        l_elb = _fmt(angles.get("left_elbow_flexion_deg"))
        r_elb = _fmt(angles.get("right_elbow_flexion_deg"))
        l_kne = _fmt(angles.get("left_knee_flexion_deg"))
        r_kne = _fmt(angles.get("right_knee_flexion_deg"))

        shrug_flag = compensations.get("shoulder_shrug")
        trunk_flag = compensations.get("trunk_lean")
        shrug_str = "DETECTED" if shrug_flag is True else ("NORMAL" if shrug_flag is False else "--")
        trunk_str = "DETECTED" if trunk_flag is True else ("NORMAL" if trunk_flag is False else "--")

        # Truncate exercise name to ensure prefix + name fits MAX_LABEL_CHARS
        prefix = "Exercise: "
        max_name_len = MAX_LABEL_CHARS - len(prefix)
        raw_name = str(exercise_name or "")
        if len(raw_name) > max_name_len:
            clean_name = raw_name[:max(0, max_name_len - 3)] + "..."
        else:
            clean_name = raw_name
        exercise_label = prefix + clean_name

        lines = [
            (exercise_label, "#ffffff"),
            (status_text, status_color),
            (f"Shoulder Abd: L {l_abd} | R {r_abd}", "#00c8ff"),
            (f"Elbow Flex: L {l_elb} | R {r_elb}", "#ffd400"),
            (f"Knee Flex: L {l_kne} | R {r_kne}", "#3cff6e"),
            (f"Shrug: {shrug_str} | Trunk Lean: {trunk_str}",
             "#ff3333" if (shrug_flag is True or trunk_flag is True) else "#88ff88"),
        ]

        step = 0.045 * h
        y2 = max(0.0, min(y1 + step * (len(lines) + 0.8), float(h)))

        # Translucent dashboard background box: uniform #102030 with opacity=0.7
        g.polygon(((x1, y1), (x2, y1), (x2, y2), (x1, y2)), id="panel-bg",
                  color="#ffffff", line_width=1.5, fill=True,
                  fill_color="#102030", opacity=0.7)

        for idx, (text, color) in enumerate(lines):
            py = max(0.0, min(y1 + step * (idx + 1.2), float(h)))
            px = max(0.0, min(x1 + 0.015 * w, float(w)))
            safe_text = text[:MAX_LABEL_CHARS]
            g.point(px, py, id=f"panel-line-{idx}", label=safe_text, color=color, point_radius=1.0)


__all__ = ["RehabGeometryRenderer"]
