"""Shoulder Abduction and Elevation rehabilitation exercise tracker."""
from __future__ import annotations

from typing import Any, Optional

try:
    from ..kinematics import (
        DebounceFilter,
        calc_shoulder_abduction,
        calc_shoulder_shrug,
        calc_trunk_lean,
    )
    from ..topology import PoseJoints
except (ImportError, ValueError):
    from kinematics import (
        DebounceFilter,
        calc_shoulder_abduction,
        calc_shoulder_shrug,
        calc_trunk_lean,
    )
    from topology import PoseJoints

from .base import BaseExerciseTracker, ExerciseResult, FeedbackList, LimbPair, body_place


class ShoulderAbductionTracker(BaseExerciseTracker):
    """Tracks shoulder abduction and elevation for frozen shoulder / rotator cuff rehabilitation.

    Stages / Phases:
        - rest: abduction angle < 30°
        - abducting: 30° <= angle < peak_threshold_deg (default 140°)
        - peak_hold: angle >= peak_threshold_deg; left below peak_threshold_deg - 10°
        - lowering: returning towards rest; crossing < 40° triggers repetition count increment.

    Compensations:
        - shoulder_shrug: scapular elevation / shrug compensation (via calc_shoulder_shrug)
        - lateral_trunk_lean: lateral trunk tilting to assist arm lift (via calc_trunk_lean)
    """

    def __init__(self,
                 debounce_frames: int = 1,
                 shrug_threshold_deg: float = 10.0,
                 trunk_lean_threshold_deg: float = 12.0,
                 peak_threshold_deg: float = 140.0,
                 side: str = "auto",
                 min_conf: float = 0.4) -> None:
        super().__init__(exercise_name="shoulder_abduction", debounce_frames=debounce_frames, min_conf=min_conf)
        self.shrug_threshold_deg = float(shrug_threshold_deg)
        self.trunk_lean_threshold_deg = float(trunk_lean_threshold_deg)
        self.peak_threshold_deg = float(peak_threshold_deg)
        self.side = side.lower()

        self.arms = LimbPair(("rest", "abducting", "peak_hold", "lowering"), self._next_stage, max, self.debounce_frames)

        # Compensation debouncers
        self.shrug_filter = DebounceFilter(trigger_frames=self.debounce_frames, recovery_frames=self.debounce_frames)
        self.trunk_filter = DebounceFilter(trigger_frames=self.debounce_frames, recovery_frames=self.debounce_frames)

        self.reset()

    def reset(self) -> None:
        """Reset internal counters, filters, and state machine."""
        self.reps = 0
        self.phase = "rest"
        self.current_rom_deg = 0.0
        self.min_angle = 0.0
        self.max_angle = 0.0
        self.peak_rom_deg = 0.0
        self.valid = False
        self.status = "UNKNOWN"
        self.score = 100.0
        self.compensations = {
            "shoulder_shrug": None,
            "lateral_trunk_lean": None,
        }
        self.metrics = {
            "abduction_angle_deg": None,
            "shrug_deg": None,
            "trunk_lean_deg": None,
            "min_angle": 0.0,
            "max_angle": 0.0,
            "peak_threshold_deg": self.peak_threshold_deg,
        }
        self.feedback = FeedbackList(["放松手臂，准备外展 / Arm at rest, ready to abduct"])
        self._manual_active_comps = None

        self.arms.reset()
        self.shrug_filter.reset()
        self.trunk_filter.reset()

    def _next_stage(self, phase: str, angle: float, _max_angle: float) -> str:
        """Movement stage for this abduction angle, given the current stage."""
        if phase == "rest":
            return "abducting" if angle >= 30.0 else "rest"
        if angle >= self.peak_threshold_deg:
            return "peak_hold"
        if phase == "abducting":
            return "rest" if angle < 30.0 else "abducting"
        if phase == "peak_hold":
            return "lowering" if angle < self.peak_threshold_deg - 10.0 else "peak_hold"
        return "rest" if angle < 40.0 else "lowering"

    def update(self, keypoints: Any, timestamp_sec: Optional[float] = None) -> ExerciseResult:
        """Process keypoints for current frame and update shoulder abduction state."""
        joints = PoseJoints.from_pose(keypoints, min_conf=self.min_conf)

        # Validate required anatomical landmarks
        has_left_arm = joints.has_required("left_hip", "left_shoulder", "left_elbow", min_conf=self.min_conf)
        has_right_arm = joints.has_required("right_hip", "right_shoulder", "right_elbow", min_conf=self.min_conf)

        valid = False
        if self.side == "left":
            valid = has_left_arm
        elif self.side == "right":
            valid = has_right_arm
        else:  # auto
            valid = has_left_arm or has_right_arm

        if not valid:
            self.valid = False
            self.status = "INVALID"
            self.score = None
            self.current_rom_deg = None
            self.arms.interrupt()
            self.shrug_filter.reset()
            self.trunk_filter.reset()
            self.compensations = {
                "shoulder_shrug": None,
                "lateral_trunk_lean": None,
            }
            self.metrics = {
                "abduction_angle_deg": None,
                "shrug_deg": None,
                "trunk_lean_deg": None,
                "min_angle": self.min_angle,
                "max_angle": self.max_angle,
                "peak_threshold_deg": self.peak_threshold_deg,
            }
            self.feedback = FeedbackList(["缺少肩部或躯干关键点，无法评估肩外展 / Missing shoulder or trunk keypoints, unable to evaluate"])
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

        self.valid = True

        # Extract joints safely
        l_hip = joints.get_2d("left_hip", self.min_conf)
        r_hip = joints.get_2d("right_hip", self.min_conf)
        l_shoulder = joints.get_2d("left_shoulder", self.min_conf)
        r_shoulder = joints.get_2d("right_shoulder", self.min_conf)
        l_elbow = joints.get_2d("left_elbow", self.min_conf)
        r_elbow = joints.get_2d("right_elbow", self.min_conf)

        angles = {"left": calc_shoulder_abduction(l_hip, l_shoulder, l_elbow),
                  "right": calc_shoulder_abduction(r_hip, r_shoulder, r_elbow)}
        if self.side in angles:
            angles = {self.side: angles[self.side]}
        self.reps += self.arms.update(angles, body_place(joints, self.min_conf), timestamp_sec)
        arm = self.arms.active

        if arm is not None:
            self.current_rom_deg = arm.angle
            self.phase = arm.phase
            self.min_angle, self.max_angle = arm.min_angle, arm.max_angle
            self.peak_rom_deg = max(0.0, self.max_angle - self.min_angle)
        else:
            self.current_rom_deg = None
            self.arms.interrupt()
            self.valid = False
            self.status = "INVALID"
            self.score = None
            self.shrug_filter.reset()
            self.trunk_filter.reset()
            self.compensations = {
                "shoulder_shrug": None,
                "lateral_trunk_lean": None,
            }
            self.metrics = {
                "abduction_angle_deg": None,
                "shrug_deg": None,
                "trunk_lean_deg": None,
                "min_angle": self.min_angle,
                "max_angle": self.max_angle,
                "peak_threshold_deg": self.peak_threshold_deg,
            }
            self.feedback = FeedbackList(["姿态几何退化或关节点重合，无法计算运动角度 / Degenerate pose geometry or coincident joints, unable to calculate angle"])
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

        # Detect Compensations
        # 1. Shoulder Shrug
        can_calc_shrug = joints.has_required("left_shoulder", "right_shoulder", min_conf=self.min_conf)
        if can_calc_shrug:
            shrug = calc_shoulder_shrug(l_shoulder, r_shoulder)
            raw_shrug = (shrug is not None and shrug > self.shrug_threshold_deg)
            debounced_shrug: Optional[bool] = self.shrug_filter.update(raw_shrug, timestamp_sec=timestamp_sec)
        else:
            shrug = None
            debounced_shrug = None
            self.shrug_filter.reset()

        # 2. Lateral Trunk Lean
        can_calc_trunk = joints.has_required("left_shoulder", "right_shoulder", "left_hip", "right_hip", min_conf=self.min_conf)
        if can_calc_trunk:
            trunk_lean = calc_trunk_lean(l_shoulder, r_shoulder, l_hip, r_hip)
            raw_trunk = (trunk_lean is not None and trunk_lean > self.trunk_lean_threshold_deg)
            debounced_trunk: Optional[bool] = self.trunk_filter.update(raw_trunk, timestamp_sec=timestamp_sec)
        else:
            trunk_lean = None
            debounced_trunk = None
            self.trunk_filter.reset()

        self.compensations = {
            "shoulder_shrug": debounced_shrug,
            "lateral_trunk_lean": debounced_trunk,
        }

        self.metrics = {
            "abduction_angle_deg": self.current_rom_deg,
            "shrug_deg": shrug,
            "trunk_lean_deg": trunk_lean,
            "min_angle": self.min_angle,
            "max_angle": self.max_angle,
            "peak_threshold_deg": self.peak_threshold_deg,
        }

        # Status & Score determination
        has_true = any(v is True for v in self.compensations.values())
        has_none = any(v is None for v in self.compensations.values())

        if has_none:
            if has_true:
                self.status = "COMPENSATION DETECTED"
                self.score = None
            else:
                self.status = "UNKNOWN"
                self.score = None
        else:
            if has_true:
                self.status = "COMPENSATION DETECTED"
                score = 100.0
                if debounced_shrug is True:
                    score -= 25.0
                if debounced_trunk is True:
                    score -= 20.0
                self.score = max(0.0, min(100.0, score))
            else:
                self.status = "NORMAL"
                self.score = 100.0

        # Feedback generation
        feedback_list = FeedbackList()
        if debounced_shrug is True:
            feedback_list.append("沉肩放松，避免耸肩借力 / Relax shoulders, avoid shrugging")
        if debounced_trunk is True:
            feedback_list.append("保持躯干直立，避免身体侧倾 / Keep trunk upright, avoid leaning sideways")

        if not feedback_list:
            if has_none:
                feedback_list.append("部分代偿关节受阻或未检测，无法完整评估动作质量 / Compensation joints occluded or undetected, unable to fully evaluate form")
            elif self.phase == "rest":
                if self.reps > 0:
                    feedback_list.append("动作标准，继续保持 / Great form, keep it up!")
                else:
                    feedback_list.append("放松手臂，准备外展 / Arm at rest, ready to abduct")
            elif self.phase == "abducting":
                feedback_list.append("缓慢侧平举起手臂 / Smoothly raise arm outwards")
            elif self.phase == "peak_hold":
                feedback_list.append("到达顶点，短暂停留 / Hold at peak elevation")
            elif self.phase == "lowering":
                feedback_list.append("平稳缓慢下落 / Slowly lower arm back down")

        self.feedback = feedback_list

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


__all__ = ["ShoulderAbductionTracker"]
