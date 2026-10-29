"""Core kinematics and posture analysis for rehabilitation monitoring.

Pure mathematical functions and stateful debounce filters with zero hardware dependencies.
Keypoints strictly adhere to COCO-17 format:
    0: nose, 1: l_eye, 2: r_eye, 3: l_ear, 4: r_ear,
    5: l_shoulder, 6: r_shoulder, 7: l_elbow, 8: r_elbow,
    9: l_wrist, 10: r_wrist, 11: l_hip, 12: r_hip,
    13: l_knee, 14: r_knee, 15: l_ankle, 16: r_ankle.
"""
from __future__ import annotations

import math
import numbers
from typing import Any, Optional, Sequence, Tuple, Union

# COCO-17 standard keypoint indices
COCO_NOSE = 0
COCO_L_EYE = 1
COCO_R_EYE = 2
COCO_L_EAR = 3
COCO_R_EAR = 4
COCO_L_SHOULDER = 5
COCO_R_SHOULDER = 6
COCO_L_ELBOW = 7
COCO_R_ELBOW = 8
COCO_L_WRIST = 9
COCO_R_WRIST = 10
COCO_L_HIP = 11
COCO_R_HIP = 12
COCO_L_KNEE = 13
COCO_R_KNEE = 14
COCO_L_ANKLE = 15
COCO_R_ANKLE = 16

KEYPOINT_NAME_MAP = {
    0: "nose",
    1: "l_eye", 2: "r_eye", 3: "l_ear", 4: "r_ear",
    5: "l_shoulder", 6: "r_shoulder",
    7: "l_elbow", 8: "r_elbow",
    9: "l_wrist", 10: "r_wrist",
    11: "l_hip", 12: "r_hip",
    13: "l_knee", 14: "r_knee",
    15: "l_ankle", 16: "r_ankle",
}

Point2D = Tuple[float, float]


def extract_point(keypoints: Any, index: int, min_conf: float = 0.4) -> Optional[Point2D]:
    """Extract and validate a 2D keypoint by COCO-17 index.

    Supports list, tuple, dict, and numpy.ndarray structures.
    Returns (x, y) if coordinates are finite real numbers and confidence >= min_conf.
    Returns None if missing, below threshold, non-finite, or invalid.
    Never returns NaN, Inf, or dummy (0, 0).
    """
    if keypoints is None:
        return None

    pt = None
    if isinstance(keypoints, dict):
        if index in keypoints:
            pt = keypoints[index]
        elif str(index) in keypoints:
            pt = keypoints[str(index)]
        elif index in KEYPOINT_NAME_MAP and KEYPOINT_NAME_MAP[index] in keypoints:
            pt = keypoints[KEYPOINT_NAME_MAP[index]]
        elif "keypoints" in keypoints:
            return extract_point(keypoints["keypoints"], index, min_conf=min_conf)
    elif hasattr(keypoints, "__getitem__"):
        try:
            if hasattr(keypoints, "__len__"):
                if 0 <= index < len(keypoints):
                    pt = keypoints[index]
            else:
                pt = keypoints[index]
        except (IndexError, KeyError, TypeError):
            return None

    if pt is None:
        return None

    if isinstance(pt, dict):
        x = pt.get("x")
        y = pt.get("y")
        conf = pt.get("conf", pt.get("score", 1.0))
    elif hasattr(pt, "__getitem__"):
        try:
            pt_len = len(pt) if hasattr(pt, "__len__") else 0
            if pt_len < 2:
                return None
            x = pt[0]
            y = pt[1]
            conf = pt[2] if pt_len >= 3 and pt[2] is not None else 1.0
        except (IndexError, TypeError):
            return None
    else:
        return None

    if isinstance(x, bool) or isinstance(y, bool) or isinstance(conf, bool):
        return None
    if type(x).__name__ == "bool_" or type(y).__name__ == "bool_" or type(conf).__name__ == "bool_":
        return None

    try:
        fx, fy, fconf = float(x), float(y), float(conf)
    except (TypeError, ValueError):
        return None

    if not (math.isfinite(fx) and math.isfinite(fy) and math.isfinite(fconf)):
        return None
    if fconf < min_conf:
        return None

    return (fx, fy)


def calc_angle_2vec(v1: Sequence[float], v2: Sequence[float]) -> Optional[float]:
    """Calculate the interior angle (in degrees, [0.0, 180.0]) between two 2D vectors.

    Returns None if either vector has near-zero magnitude or non-finite components.
    """
    if len(v1) < 2 or len(v2) < 2:
        return None
    x1, y1 = float(v1[0]), float(v1[1])
    x2, y2 = float(v2[0]), float(v2[1])
    if not (math.isfinite(x1) and math.isfinite(y1) and math.isfinite(x2) and math.isfinite(y2)):
        return None

    len1 = math.hypot(x1, y1)
    len2 = math.hypot(x2, y2)
    if len1 < 1e-7 or len2 < 1e-7:
        return None

    dot = x1 * x2 + y1 * y2
    cos_val = max(-1.0, min(1.0, dot / (len1 * len2)))
    return math.degrees(math.acos(cos_val))


def calc_angle_3pt(a: Optional[Point2D],
                   b: Optional[Point2D],
                   c: Optional[Point2D]) -> Optional[float]:
    """Calculate the interior angle at vertex b formed by endpoints a and c.

    b is the central vertex (vectors BA and BC).
    Returns degrees in [0.0, 180.0] or None if any point is missing/invalid.
    """
    if a is None or b is None or c is None:
        return None
    ba = (a[0] - b[0], a[1] - b[1])
    bc = (c[0] - b[0], c[1] - b[1])
    return calc_angle_2vec(ba, bc)


def calc_elbow_flexion(shoulder: Optional[Point2D],
                       elbow: Optional[Point2D],
                       wrist: Optional[Point2D]) -> Optional[float]:
    """Calculate elbow flexion angle in degrees (elbow_flexion_deg).

    Inner angle of the shoulder-elbow-wrist three points (vertex: elbow).
    Straight arm: 180.0°.
    90° right-angle bend: 90.0°.
    """
    return calc_angle_3pt(shoulder, elbow, wrist)


def calc_knee_flexion(hip: Optional[Point2D],
                      knee: Optional[Point2D],
                      ankle: Optional[Point2D]) -> Optional[float]:
    """Calculate knee flexion angle in degrees (knee_flexion_deg).

    Inner angle of the hip-knee-ankle three points (vertex: knee).
    Standing upright straight leg: 180.0°.
    Squat parallel bend: ~90.0°.
    """
    return calc_angle_3pt(hip, knee, ankle)


def calc_shoulder_abduction(hip: Optional[Point2D],
                            shoulder: Optional[Point2D],
                            elbow: Optional[Point2D]) -> Optional[float]:
    """Calculate shoulder abduction angle in degrees (shoulder_abduction_deg).

    Angle between ipsilateral trunk axis (shoulder -> hip) and upper arm (shoulder -> elbow).
    Arm naturally hanging down flush with trunk: 0.0°.
    Lateral raise: 90.0°.
    Raised straight overhead: 180.0°.
    """
    if hip is None or shoulder is None or elbow is None:
        return None
    v_torso = (hip[0] - shoulder[0], hip[1] - shoulder[1])
    v_arm = (elbow[0] - shoulder[0], elbow[1] - shoulder[1])
    return calc_angle_2vec(v_torso, v_arm)


def calc_trunk_lean(l_shoulder: Optional[Point2D],
                    r_shoulder: Optional[Point2D],
                    l_hip: Optional[Point2D],
                    r_hip: Optional[Point2D]) -> Optional[float]:
    """Calculate trunk lean angle in degrees (trunk_lean_deg).

    Angle between the trunk axis (spine line from shoulder center to pelvis center,
    pointing downward) and the vertical downward direction.
    Upright posture: 0.0°.
    Sideways tilt of theta degrees: theta (absolute value).
    Returns None if points are missing, non-finite, or in inverted/lying posture (dy < 0).
    """
    if l_shoulder is None or r_shoulder is None or l_hip is None or r_hip is None:
        return None

    try:
        sx1, sy1 = float(l_shoulder[0]), float(l_shoulder[1])
        sx2, sy2 = float(r_shoulder[0]), float(r_shoulder[1])
        px1, py1 = float(l_hip[0]), float(l_hip[1])
        px2, py2 = float(r_hip[0]), float(r_hip[1])
    except (TypeError, ValueError, IndexError):
        return None

    if not all(math.isfinite(v) for v in (sx1, sy1, sx2, sy2, px1, py1, px2, py2)):
        return None

    s_cx = (sx1 + sx2) / 2.0
    s_cy = (sy1 + sy2) / 2.0
    p_cx = (px1 + px2) / 2.0
    p_cy = (py1 + py2) / 2.0

    if not all(math.isfinite(v) for v in (s_cx, s_cy, p_cx, p_cy)):
        return None

    # Vector from shoulder center to pelvis center
    dx = p_cx - s_cx
    dy = p_cy - s_cy
    if not (math.isfinite(dx) and math.isfinite(dy)):
        return None

    # Protection against lying or inverted postures where pelvis is above shoulders
    if dy < 0:
        return None

    hypot = math.hypot(dx, dy)
    if not math.isfinite(hypot) or hypot < 1e-7:
        return None

    # Angle with vertical downward vector (0, 1)
    cos_val = max(-1.0, min(1.0, dy / hypot))
    val = abs(math.degrees(math.acos(cos_val)))
    return val if math.isfinite(val) else None


def calc_shoulder_tilt(l_shoulder: Optional[Point2D],
                       r_shoulder: Optional[Point2D]) -> Optional[float]:
    """Calculate shoulder tilt angle in degrees (shoulder_tilt_deg).

    Absolute acute angle between left-shoulder-to-right-shoulder vector and horizontal line.
    Level shoulders: 0.0°.
    Tilted shoulders: > 0.0°.
    Returns None if points are missing, non-finite, or coincident.
    """
    if l_shoulder is None or r_shoulder is None:
        return None

    try:
        lx, ly = float(l_shoulder[0]), float(l_shoulder[1])
        rx, ry = float(r_shoulder[0]), float(r_shoulder[1])
    except (TypeError, ValueError, IndexError):
        return None

    if not all(math.isfinite(v) for v in (lx, ly, rx, ry)):
        return None

    dx = rx - lx
    dy = ry - ly
    if not (math.isfinite(dx) and math.isfinite(dy)):
        return None

    hypot = math.hypot(dx, dy)
    if not math.isfinite(hypot) or hypot < 1e-7:
        return None

    val = abs(math.degrees(math.atan2(abs(dy), abs(dx))))
    return val if math.isfinite(val) else None


class DebounceFilter:
    """Hysteresis / debounce filter for binary state transitions over sequential frames.

    - Triggering: condition must remain True for `trigger_frames` consecutive frames.
    - Recovery: condition must remain False for `recovery_frames` consecutive frames.
    - Missing / low-confidence data: when condition is None, returns None and resets streaks.
    """

    def __init__(self, trigger_frames: int = 3, recovery_frames: int = 3) -> None:
        self.trigger_frames = max(1, int(trigger_frames))
        self.recovery_frames = max(1, int(recovery_frames))
        self.state: bool = False
        self.consecutive_true: int = 0
        self.consecutive_false: int = 0

    def update(self, condition: Optional[bool]) -> Optional[bool]:
        """Process current frame's raw binary condition.

        Returns debounced state (True/False) or None if condition is indeterminate.
        """
        if condition is None:
            self.consecutive_true = 0
            self.consecutive_false = 0
            return None

        if condition:
            self.consecutive_false = 0
            self.consecutive_true += 1
            if not self.state and self.consecutive_true >= self.trigger_frames:
                self.state = True
        else:
            self.consecutive_true = 0
            self.consecutive_false += 1
            if self.state and self.consecutive_false >= self.recovery_frames:
                self.state = False

        return self.state

    def reset(self) -> None:
        """Reset internal filter states."""
        self.state = False
        self.consecutive_true = 0
        self.consecutive_false = 0


class RehabKinematicsAnalyzer:
    """Coordinates rehabilitation exercise angles and debounced compensation detection."""

    def __init__(self,
                 shrug_threshold_deg: float = 10.0,
                 trunk_lean_threshold_deg: float = 12.0,
                 debounce_frames: int = 3,
                 min_conf: float = 0.4) -> None:
        self._shrug_threshold_deg = 10.0
        self._trunk_lean_threshold_deg = 12.0
        self._debounce_frames = 3
        self._min_conf = 0.4
        self.shrug_debouncer = DebounceFilter(3, 3)
        self.trunk_debouncer = DebounceFilter(3, 3)
        self.update_params(
            shrug_threshold_deg=shrug_threshold_deg,
            trunk_lean_threshold_deg=trunk_lean_threshold_deg,
            debounce_frames=debounce_frames,
            min_conf=min_conf,
        )

    @property
    def shrug_threshold_deg(self) -> float:
        return self._shrug_threshold_deg

    @shrug_threshold_deg.setter
    def shrug_threshold_deg(self, v: float) -> None:
        try:
            val = float(v)
            if not math.isfinite(val):
                val = 10.0
        except (TypeError, ValueError):
            val = 10.0
        self._shrug_threshold_deg = max(1.0, min(val, 90.0))

    @property
    def trunk_lean_threshold_deg(self) -> float:
        return self._trunk_lean_threshold_deg

    @trunk_lean_threshold_deg.setter
    def trunk_lean_threshold_deg(self, v: float) -> None:
        try:
            val = float(v)
            if not math.isfinite(val):
                val = 12.0
        except (TypeError, ValueError):
            val = 12.0
        self._trunk_lean_threshold_deg = max(1.0, min(val, 90.0))

    @property
    def min_conf(self) -> float:
        return self._min_conf

    @min_conf.setter
    def min_conf(self, v: float) -> None:
        try:
            val = float(v)
            if not math.isfinite(val):
                val = 0.4
        except (TypeError, ValueError):
            val = 0.4
        self._min_conf = max(0.0, min(val, 1.0))

    @property
    def debounce_frames(self) -> int:
        return self._debounce_frames

    @debounce_frames.setter
    def debounce_frames(self, v: int) -> None:
        try:
            df = int(v)
        except (TypeError, ValueError):
            df = 3
        self._debounce_frames = max(1, min(df, 120))
        if hasattr(self, "shrug_debouncer") and self.shrug_debouncer is not None:
            self.shrug_debouncer.trigger_frames = self._debounce_frames
            self.shrug_debouncer.recovery_frames = self._debounce_frames
        if hasattr(self, "trunk_debouncer") and self.trunk_debouncer is not None:
            self.trunk_debouncer.trigger_frames = self._debounce_frames
            self.trunk_debouncer.recovery_frames = self._debounce_frames

    def update_params(self,
                      shrug_threshold_deg: Optional[float] = None,
                      trunk_lean_threshold_deg: Optional[float] = None,
                      debounce_frames: Optional[int] = None,
                      min_conf: Optional[float] = None) -> None:
        """Validate, clamp, and update analyzer parameters."""
        if shrug_threshold_deg is not None:
            self.shrug_threshold_deg = shrug_threshold_deg
        if trunk_lean_threshold_deg is not None:
            self.trunk_lean_threshold_deg = trunk_lean_threshold_deg
        if min_conf is not None:
            self.min_conf = min_conf
        if debounce_frames is not None:
            self.debounce_frames = debounce_frames

    def reset(self) -> None:
        """Reset debouncers to initial state."""
        self.shrug_debouncer.reset()
        self.trunk_debouncer.reset()

    def analyze(self, keypoints: Any) -> dict[str, Any]:
        """Perform comprehensive kinematic posture and compensation analysis on a frame.

        Returns:
            dict containing:
                - angles: dict of joint and posture angles in degrees (or None)
                - compensations: dict of debounced compensation states (bool or None)
                - raw_compensations: dict of instantaneous condition checks (bool or None)
                - status: "NORMAL" | "COMPENSATION DETECTED" | "UNKNOWN"
                - valid_points: dict of validated (x, y) coordinates keyed by COCO index
        """
        valid_points: dict[int, Point2D] = {}
        for idx in range(17):
            pt = extract_point(keypoints, idx, min_conf=self.min_conf)
            if pt is not None:
                valid_points[idx] = pt

        l_shoulder = valid_points.get(COCO_L_SHOULDER)
        r_shoulder = valid_points.get(COCO_R_SHOULDER)
        l_elbow = valid_points.get(COCO_L_ELBOW)
        r_elbow = valid_points.get(COCO_R_ELBOW)
        l_wrist = valid_points.get(COCO_L_WRIST)
        r_wrist = valid_points.get(COCO_R_WRIST)
        l_hip = valid_points.get(COCO_L_HIP)
        r_hip = valid_points.get(COCO_R_HIP)
        l_knee = valid_points.get(COCO_L_KNEE)
        r_knee = valid_points.get(COCO_R_KNEE)
        l_ankle = valid_points.get(COCO_L_ANKLE)
        r_ankle = valid_points.get(COCO_R_ANKLE)

        # Joint angle computations
        l_elbow_flex = calc_elbow_flexion(l_shoulder, l_elbow, l_wrist)
        r_elbow_flex = calc_elbow_flexion(r_shoulder, r_elbow, r_wrist)
        l_knee_flex = calc_knee_flexion(l_hip, l_knee, l_ankle)
        r_knee_flex = calc_knee_flexion(r_hip, r_knee, r_ankle)
        l_shoulder_abd = calc_shoulder_abduction(l_hip, l_shoulder, l_elbow)
        r_shoulder_abd = calc_shoulder_abduction(r_hip, r_shoulder, r_elbow)
        trunk_lean = calc_trunk_lean(l_shoulder, r_shoulder, l_hip, r_hip)
        shoulder_tilt = calc_shoulder_tilt(l_shoulder, r_shoulder)

        angles = {
            "left_elbow_flexion_deg": l_elbow_flex,
            "right_elbow_flexion_deg": r_elbow_flex,
            "left_knee_flexion_deg": l_knee_flex,
            "right_knee_flexion_deg": r_knee_flex,
            "left_shoulder_abduction_deg": l_shoulder_abd,
            "right_shoulder_abduction_deg": r_shoulder_abd,
            "trunk_lean_deg": trunk_lean,
            "shoulder_tilt_deg": shoulder_tilt,
        }

        # Raw compensation flags
        raw_shrug = None if shoulder_tilt is None else (shoulder_tilt > self.shrug_threshold_deg)
        raw_trunk = None if trunk_lean is None else (trunk_lean > self.trunk_lean_threshold_deg)

        # Debounced compensation flags
        debounced_shrug = self.shrug_debouncer.update(raw_shrug)
        debounced_trunk = self.trunk_debouncer.update(raw_trunk)

        compensations = {
            "shoulder_shrug": debounced_shrug,
            "trunk_lean": debounced_trunk,
        }
        raw_compensations = {
            "shoulder_shrug": raw_shrug,
            "trunk_lean": raw_trunk,
        }

        # Overall status resolution: if any compensation is True -> COMPENSATION DETECTED.
        # If no compensation is True, but either compensation is indeterminate (None) -> UNKNOWN.
        # Otherwise both are False -> NORMAL.
        if debounced_shrug is True or debounced_trunk is True:
            status = "COMPENSATION DETECTED"
        elif debounced_shrug is None or debounced_trunk is None:
            status = "UNKNOWN"
        else:
            status = "NORMAL"

        return {
            "angles": angles,
            "compensations": compensations,
            "raw_compensations": raw_compensations,
            "status": status,
            "valid_points": valid_points,
        }


__all__ = [
    "COCO_L_ANKLE",
    "COCO_L_EAR",
    "COCO_L_ELBOW",
    "COCO_L_EYE",
    "COCO_L_HIP",
    "COCO_L_KNEE",
    "COCO_L_SHOULDER",
    "COCO_L_WRIST",
    "COCO_NOSE",
    "COCO_R_ANKLE",
    "COCO_R_EAR",
    "COCO_R_ELBOW",
    "COCO_R_EYE",
    "COCO_R_HIP",
    "COCO_R_KNEE",
    "COCO_R_SHOULDER",
    "COCO_R_WRIST",
    "DebounceFilter",
    "KEYPOINT_NAME_MAP",
    "RehabKinematicsAnalyzer",
    "calc_angle_2vec",
    "calc_angle_3pt",
    "calc_elbow_flexion",
    "calc_knee_flexion",
    "calc_shoulder_abduction",
    "calc_shoulder_tilt",
    "calc_trunk_lean",
    "extract_point",
]
