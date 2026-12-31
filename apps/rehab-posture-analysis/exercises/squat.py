"""Squat / Sit-to-Stand repetition counter with view-dependent form hints."""
from __future__ import annotations

import math
from collections import deque
from statistics import median
from typing import Any, Mapping, Optional, Sequence

try:
    from ..kinematics import DebounceFilter, calc_knee_flexion
    from ..topology import BLAZEPOSE_33_INDICES, PoseJoints
except (ImportError, ValueError):
    from kinematics import DebounceFilter, calc_knee_flexion
    from topology import BLAZEPOSE_33_INDICES, PoseJoints

from .base import BaseExerciseTracker, ExerciseResult, FeedbackList, InPlace, body_place

# Knee angle gates (degrees): leave standing below DESCENT, reach the bottom at BOTTOM, stand again above STAND.
GATES_2D = {"descent": 160.0, "bottom": 100.0, "stand": 155.0}
GATES_3D = {"descent": 145.0, "bottom": 120.0, "stand": 148.0}
VIEW_FRAMES = 15
# Chosen on labelled side-view photos of correct squats and over-bent backs.
TRUNK_LEAN_DEG = 47.0
# Beyond this the camera looks at the back, where the depth of the trunk is underestimated.
BACK_VIEW_DEG = 115.0
LEAN_HINT = "身体挺直，避免过度前倾 / Keep the torso more upright"

Vec = tuple[float, float, float]


def _sub(a: Sequence[float], b: Sequence[float]) -> Vec:
    return (a[0] - b[0], a[1] - b[1], a[2] - b[2])


def _dot(a: Vec, b: Vec) -> float:
    return a[0] * b[0] + a[1] * b[1] + a[2] * b[2]


def _mid(a: Sequence[float], b: Sequence[float]) -> Vec:
    return ((a[0] + b[0]) / 2, (a[1] + b[1]) / 2, (a[2] + b[2]) / 2)


def _angle(a: Vec, b: Vec) -> Optional[float]:
    scale = math.sqrt(_dot(a, a) * _dot(b, b))
    if scale < 1e-9:
        return None
    return math.degrees(math.acos(max(-1.0, min(1.0, _dot(a, b) / scale))))


class WorldPose:
    """Body measurements from the 33 metric landmarks (x right, y down, z away from the camera).

    The camera is assumed to be level, so image "up" is taken as vertical.
    """

    def __init__(self, points: Sequence[Sequence[float]]) -> None:
        self._points = points

    def _at(self, name: str) -> Sequence[float]:
        return self._points[BLAZEPOSE_33_INDICES[name]]

    def knee_angle(self, side: str) -> Optional[float]:
        hip, knee, ankle = (self._at(f"{side}_{joint}") for joint in ("hip", "knee", "ankle"))
        return _angle(_sub(hip, knee), _sub(ankle, knee))

    def view_deg(self) -> float:
        """Direction of the line through the hips: 0 = seen from the front, 90 = side, 180 = back."""
        across = _sub(self._at("left_hip"), self._at("right_hip"))
        return math.degrees(math.atan2(abs(across[2]), across[0]))

    def trunk_lean(self) -> Optional[float]:
        """Angle between the hip-to-shoulder line and vertical."""
        up = _sub(_mid(self._at("left_shoulder"), self._at("right_shoulder")),
                  _mid(self._at("left_hip"), self._at("right_hip")))
        return _angle(up, (0.0, -1.0, 0.0))


class SquatRehabTracker(BaseExerciseTracker):
    """Counts squats / sit-to-stand repetitions and reports excessive forward lean.

    Stages / Phases: standing -> descent -> bottom -> ascent -> standing (count increment), driven by the mean
    knee angle of the visible legs. With `world` landmarks in the pose the angle is measured in 3D and works from
    every side; without them the image angle is used, squats seen from the front are missed and no hint is given.

    `compensations` holds `excessive_trunk_lean` while the camera sees the front or the side, and is empty from
    behind. It is raised only from the bottom of a squat onwards, so bending over to pick something up is ignored
    unless the knees bend as far as in a squat. Raised heels, knees moving inwards and uneven legs are not judged:
    the landmarks are not accurate enough. `score` is always None.
    """

    def __init__(self, debounce_frames: int = 1, side: str = "auto", min_conf: float = 0.4) -> None:
        super().__init__(exercise_name="squat", debounce_frames=debounce_frames, min_conf=min_conf)
        self.side = side.lower()
        self.stage_filter = DebounceFilter(trigger_frames=self.debounce_frames, recovery_frames=1)
        self.trunk_filter = DebounceFilter(self.debounce_frames, self.debounce_frames)
        self.reset()

    def reset(self) -> None:
        """Reset the counter and the state machine."""
        self.reps = 0
        self.phase = "standing"
        self.current_rom_deg = 180.0
        self.min_angle = 180.0
        self.max_angle = 180.0
        self.peak_rom_deg = 0.0
        self.valid = False
        self.status = "UNKNOWN"
        self.score = None
        self.compensations = {}
        self.metrics = {"knee_angle_deg": None, "min_angle": 180.0, "max_angle": 180.0}
        self.feedback = FeedbackList(["准备下蹲 / Ready to squat"])
        self._manual_active_comps = None
        self._last_candidate: Optional[str] = None
        self._views: deque[float] = deque(maxlen=VIEW_FRAMES)
        self._feet = InPlace(check_scale=False)  # leaning forward makes the trunk look shorter
        self.stage_filter.reset()
        self.trunk_filter.reset()

    def _next_stage(self, angle: float, gates: Mapping[str, float]) -> str:
        """Movement stage for this knee angle, given the current stage."""
        if self.phase == "standing":
            return "descent" if angle <= gates["descent"] else "standing"
        if angle <= gates["bottom"]:
            return "bottom"
        if self.phase == "descent":
            return "standing" if angle > gates["descent"] else "descent"
        return "standing" if self.phase == "ascent" and angle > gates["stand"] else "ascent"

    def _knee_angle(self, joints: PoseJoints, world: Optional[WorldPose]) -> Optional[float]:
        """Mean knee angle of the requested legs that are visible."""
        angles = []
        for side in ("left", "right") if self.side == "auto" else (self.side,):
            leg = [joints.get_2d(f"{side}_{name}", self.min_conf) for name in ("hip", "knee", "ankle")]
            angle = calc_knee_flexion(*leg)
            if angle is not None and world is not None:
                angle = world.knee_angle(side)
            if angle is not None:
                angles.append(angle)
        return sum(angles) / len(angles) if angles else None

    def _judge_lean(self, world: WorldPose, timestamp_sec: Optional[float]) -> dict[str, Optional[bool]]:
        """Debounced forward-lean hint, or nothing when the view does not support it."""
        self._views.append(world.view_deg())
        self.metrics["view_deg"] = median(self._views)
        lean = world.trunk_lean()
        if lean is None or self.metrics["view_deg"] > BACK_VIEW_DEG:
            self.trunk_filter.reset()
            return {}
        self.metrics["trunk_lean_deg"] = lean
        leaning = self.phase in ("bottom", "ascent") and lean > TRUNK_LEAN_DEG
        return {"excessive_trunk_lean": self.trunk_filter.update(leaning, timestamp_sec=timestamp_sec)}

    def update(self, keypoints: Any, timestamp_sec: Optional[float] = None) -> ExerciseResult:
        """Process one frame. `keypoints` may be a mapping that also holds the 33 `world` landmarks."""
        joints = PoseJoints.from_pose(keypoints, min_conf=self.min_conf)
        points = keypoints.get("world") if isinstance(keypoints, Mapping) else None
        world = WorldPose(points) if points else None
        knee_angle = self._knee_angle(joints, world)
        self.valid = knee_angle is not None
        self.metrics = {}
        self.compensations = {}
        if knee_angle is None:
            self.status = "INVALID"
            self.current_rom_deg = None
            self.stage_filter.reset()
            self._last_candidate = None
            self.trunk_filter.reset()
            self.feedback = FeedbackList(["缺少下肢关键点，无法计次 / Missing lower-body keypoints, unable to count"])
        else:
            self._feet.update(body_place(joints, self.min_conf, "ankle"))
            self._advance(knee_angle, GATES_2D if world is None else GATES_3D, timestamp_sec)
            if world is not None:
                self.compensations = self._judge_lean(world, timestamp_sec)
            leaning = self.compensations.get("excessive_trunk_lean")
            self.status = "COMPENSATION DETECTED" if leaning else "NORMAL" if self.compensations else "COUNTING"
            self.feedback = FeedbackList([LEAN_HINT] if leaning else [{
                "standing": "准备下蹲 / Ready to squat",
                "descent": "下蹲 / Going down",
                "bottom": "最低点 / At the bottom",
                "ascent": "起身 / Standing up",
            }[self.phase]])
        self.metrics.update(knee_angle_deg=self.current_rom_deg, min_angle=self.min_angle, max_angle=self.max_angle)
        return ExerciseResult(
            exercise_name=self.exercise_name,
            reps=self.reps,
            phase=self.phase,
            current_rom_deg=self.current_rom_deg,
            peak_rom_deg=self.peak_rom_deg,
            status=self.status,
            valid=self.valid,
            score=self.score,
            compensations=dict(self.compensations),
            metrics=dict(self.metrics),
            feedback=self.feedback,
        )

    def _advance(self, knee_angle: float, gates: Mapping[str, float], timestamp_sec: Optional[float]) -> None:
        """Move the debounced state machine by one frame."""
        self.current_rom_deg = knee_angle
        if self.phase == "standing":
            self.min_angle = self.max_angle = knee_angle
            self.peak_rom_deg = 0.0
            if self._last_candidate is None:
                self._feet.begin()
        else:
            self.min_angle = min(self.min_angle, knee_angle)
            self.max_angle = max(self.max_angle, knee_angle)
            self.peak_rom_deg = self.max_angle - self.min_angle

        candidate = self._next_stage(knee_angle, gates)
        if candidate == self.phase:
            self.stage_filter.reset()
            self._last_candidate = None
            return
        if candidate != self._last_candidate:
            self.stage_filter.reset()
            self._last_candidate = candidate
        if not self.stage_filter.update(True, timestamp_sec=timestamp_sec):
            return
        if self.phase == "ascent" and candidate == "standing":
            self.reps += not self._feet.moved
        elif candidate == "descent":
            self.min_angle = self.max_angle = knee_angle
        self.phase = candidate
        self.stage_filter.reset()
        self._last_candidate = None


__all__ = ["SquatRehabTracker"]
