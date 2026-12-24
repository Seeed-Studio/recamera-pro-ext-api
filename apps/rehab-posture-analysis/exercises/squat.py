"""Squat / Sit-to-Stand repetition counter."""
from __future__ import annotations

from typing import Any, Optional

try:
    from ..kinematics import DebounceFilter, calc_knee_flexion
    from ..topology import PoseJoints
except (ImportError, ValueError):
    from kinematics import DebounceFilter, calc_knee_flexion
    from topology import PoseJoints

from .base import BaseExerciseTracker, ExerciseResult, FeedbackList


class SquatRehabTracker(BaseExerciseTracker):
    """Counts squats / sit-to-stand repetitions. It does not judge the movement.

    `compensations` is always empty, `score` is always None and a valid frame has status "COUNTING".

    Stages / Phases (knee angle in the image, mean of the visible legs):
        - standing: angle > 160 deg
        - descent: 100 deg < angle <= 160 deg
        - bottom: angle <= 100 deg
        - ascent: angle rising from bottom to > 155 deg -> count increment

    Film from the side or at an angle: seen from the front the knee barely bends in the image.
    """

    def __init__(self, debounce_frames: int = 1, side: str = "auto", min_conf: float = 0.4) -> None:
        super().__init__(exercise_name="squat", debounce_frames=debounce_frames, min_conf=min_conf)
        self.side = side.lower()
        self.stage_filter = DebounceFilter(trigger_frames=self.debounce_frames, recovery_frames=1)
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
        self.stage_filter.reset()

    def _determine_candidate_stage(self, angle: float) -> str:
        """Determine candidate stage from current knee flexion angle and state."""
        if self.phase == "standing":
            if angle <= 160.0:
                return "descent"
            return "standing"
        elif self.phase == "descent":
            if angle <= 100.0:
                return "bottom"
            elif angle > 160.0:
                return "standing"
            return "descent"
        elif self.phase == "bottom":
            if angle > 100.0:
                return "ascent"
            return "bottom"
        elif self.phase == "ascent":
            if angle <= 100.0:
                return "bottom"
            elif angle > 155.0:
                return "standing"
            return "ascent"
        return "standing"

    def _knee_angle(self, joints: PoseJoints) -> Optional[float]:
        """Mean knee angle of the requested legs that are visible."""
        sides = ("left", "right") if self.side == "auto" else (self.side,)
        angles = [calc_knee_flexion(*(joints.get_2d(f"{side}_{name}", self.min_conf) for name in ("hip", "knee", "ankle")))
                  for side in sides]
        angles = [a for a in angles if a is not None]
        return sum(angles) / len(angles) if angles else None

    def update(self, keypoints: Any, timestamp_sec: Optional[float] = None) -> ExerciseResult:
        """Process keypoints for current frame and update the repetition count."""
        knee_angle = self._knee_angle(PoseJoints.from_pose(keypoints, min_conf=self.min_conf))
        self.valid = knee_angle is not None
        if knee_angle is None:
            self.status = "INVALID"
            self.current_rom_deg = None
            self.stage_filter.reset()
            self._last_candidate = None
            self.feedback = FeedbackList(["缺少下肢关键点，无法计次 / Missing lower-body keypoints, unable to count"])
        else:
            self.status = "COUNTING"
            self._advance(float(knee_angle), timestamp_sec)
            self.feedback = FeedbackList([{
                "standing": "准备下蹲 / Ready to squat",
                "descent": "下蹲 / Going down",
                "bottom": "最低点 / At the bottom",
                "ascent": "起身 / Standing up",
            }[self.phase]])
        self.metrics = {"knee_angle_deg": self.current_rom_deg, "min_angle": self.min_angle, "max_angle": self.max_angle}
        return ExerciseResult(
            exercise_name=self.exercise_name,
            reps=self.reps,
            phase=self.phase,
            current_rom_deg=self.current_rom_deg,
            peak_rom_deg=self.peak_rom_deg,
            status=self.status,
            valid=self.valid,
            score=self.score,
            compensations={},
            metrics=dict(self.metrics),
            feedback=self.feedback,
        )

    def _advance(self, knee_angle: float, timestamp_sec: Optional[float]) -> None:
        """Move the debounced state machine by one frame."""
        self.current_rom_deg = knee_angle

        # Update rep min/max angles
        if self.phase == "standing":
            self.min_angle = self.current_rom_deg
            self.max_angle = self.current_rom_deg
            self.peak_rom_deg = 0.0
        else:
            self.min_angle = min(self.min_angle, self.current_rom_deg)
            self.max_angle = max(self.max_angle, self.current_rom_deg)
            self.peak_rom_deg = max(0.0, self.max_angle - self.min_angle)

        # Determine candidate stage
        candidate_stage = self._determine_candidate_stage(self.current_rom_deg)

        # Debounced stage transitions
        if candidate_stage != self.phase:
            if candidate_stage != self._last_candidate:
                self.stage_filter.reset()
                self._last_candidate = candidate_stage
            triggered = self.stage_filter.update(True, timestamp_sec=timestamp_sec)
            if triggered:
                if self.phase == "ascent" and candidate_stage == "standing":
                    self.reps += 1
                    self.peak_rom_deg = max(0.0, self.max_angle - self.min_angle)
                self.phase = candidate_stage
                self.stage_filter.reset()
                self._last_candidate = None
                if candidate_stage == "descent":
                    self.min_angle = self.current_rom_deg
                    self.max_angle = self.current_rom_deg
        else:
            self.stage_filter.reset()
            self._last_candidate = None


__all__ = ["SquatRehabTracker"]
