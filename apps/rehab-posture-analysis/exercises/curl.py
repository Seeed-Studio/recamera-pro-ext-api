"""Bicep Curl / Elbow Flexion rehabilitation exercise tracker."""
from __future__ import annotations

import math
from typing import Any, Optional

try:
    from ..kinematics import (
        DebounceFilter,
        calc_elbow_flexion,
        calc_trunk_lean,
    )
    from ..topology import PoseJoints
except (ImportError, ValueError):
    from kinematics import (
        DebounceFilter,
        calc_elbow_flexion,
        calc_trunk_lean,
    )
    from topology import PoseJoints

from .base import BaseExerciseTracker, ExerciseResult, FeedbackList, LimbPair, body_place

# Length of the upper arm relative to the trunk; an arm that points at the camera looks shorter than this.
UPPER_ARM = 0.53


class BicepCurlTracker(BaseExerciseTracker):
    """Tracks bicep curl / elbow flexion rehabilitation exercises and compensations.

    Stages / Phases:
        - extended: elbow angle > 145°
        - flexing: 75° <= angle <= 145°
        - peak: angle < 75°
        - extending: returning towards extension; crossing > 140° triggers repetition count increment.

    Compensations:
        - backward_trunk_lean: trunk leaning back > 15° to swing weight (via calc_trunk_lean)
        - elbow_flare: elbow drifting outward laterally away from trunk
    """

    def __init__(self,
                 debounce_frames: int = 1,
                 backward_lean_threshold_deg: float = 15.0,
                 elbow_flare_ratio_threshold: float = 0.45,
                 side: str = "auto",
                 min_conf: float = 0.4) -> None:
        super().__init__(exercise_name="bicep_curl", debounce_frames=debounce_frames, min_conf=min_conf)
        self.backward_lean_threshold_deg = float(backward_lean_threshold_deg)
        self.elbow_flare_ratio_threshold = float(elbow_flare_ratio_threshold)
        self.side = side.lower()

        self.arms = LimbPair(("extended", "flexing", "peak", "extending"), self._next_stage, min, self.debounce_frames)

        # Compensation debouncers
        self.trunk_filter = DebounceFilter(trigger_frames=self.debounce_frames, recovery_frames=self.debounce_frames)
        self.flare_filter = DebounceFilter(trigger_frames=self.debounce_frames, recovery_frames=self.debounce_frames)

        self.reset()

    def reset(self) -> None:
        """Reset internal counters, filters, and state machine."""
        self.reps = 0
        self.phase = "extended"
        self.current_rom_deg = 180.0
        self.min_angle = 180.0
        self.max_angle = 180.0
        self.peak_rom_deg = 0.0
        self.valid = False
        self.status = "UNKNOWN"
        self.score = 100.0
        self.compensations = {
            "backward_trunk_lean": None,
            "elbow_flare": None,
        }
        self.metrics = {
            "elbow_angle_deg": None,
            "trunk_lean_deg": None,
            "flare_ratio": None,
            "min_angle": 180.0,
            "max_angle": 180.0,
        }
        self.feedback = FeedbackList(["手臂伸直，准备弯举 / Arm extended, ready to curl"])
        self._manual_active_comps = None

        self.arms.reset()
        self.trunk_filter.reset()
        self.flare_filter.reset()

    @staticmethod
    def _next_stage(phase: str, angle: float, _max_angle: float) -> str:
        """Movement stage for this elbow angle, given the current stage."""
        if phase == "extended":
            return "flexing" if angle <= 145.0 else "extended"
        if angle < 75.0:
            return "peak"
        if phase == "flexing":
            return "extended" if angle > 155.0 else "flexing"
        return "extended" if phase == "extending" and angle > 140.0 else "extending"

    def update(self, keypoints: Any, timestamp_sec: Optional[float] = None) -> ExerciseResult:
        """Process keypoints for current frame and update bicep curl tracking state."""
        joints = PoseJoints.from_pose(keypoints, min_conf=self.min_conf)

        # Validate required anatomical landmarks
        has_left_arm = joints.has_required("left_shoulder", "left_elbow", "left_wrist", min_conf=self.min_conf)
        has_right_arm = joints.has_required("right_shoulder", "right_elbow", "right_wrist", min_conf=self.min_conf)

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
            self.trunk_filter.reset()
            self.flare_filter.reset()
            self.compensations = {
                "backward_trunk_lean": None,
                "elbow_flare": None,
            }
            self.metrics = {
                "elbow_angle_deg": None,
                "trunk_lean_deg": None,
                "flare_ratio": None,
                "min_angle": self.min_angle,
                "max_angle": self.max_angle,
            }
            self.feedback = FeedbackList(["缺少手臂关键点，无法评估弯举动作 / Missing arm keypoints, unable to evaluate bicep curl"])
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
        l_shoulder = joints.get_2d("left_shoulder", self.min_conf)
        r_shoulder = joints.get_2d("right_shoulder", self.min_conf)
        l_elbow = joints.get_2d("left_elbow", self.min_conf)
        r_elbow = joints.get_2d("right_elbow", self.min_conf)
        l_wrist = joints.get_2d("left_wrist", self.min_conf)
        r_wrist = joints.get_2d("right_wrist", self.min_conf)
        l_hip = joints.get_2d("left_hip", self.min_conf)
        r_hip = joints.get_2d("right_hip", self.min_conf)

        angles = {"left": calc_elbow_flexion(l_shoulder, l_elbow, l_wrist),
                  "right": calc_elbow_flexion(r_shoulder, r_elbow, r_wrist)}
        if self.side in angles:
            angles = {self.side: angles[self.side]}
        place = body_place(joints, self.min_conf)
        self.reps += self.arms.update(angles, place, timestamp_sec)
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
            self.trunk_filter.reset()
            self.flare_filter.reset()
            self.compensations = {
                "backward_trunk_lean": None,
                "elbow_flare": None,
            }
            self.metrics = {
                "elbow_angle_deg": None,
                "trunk_lean_deg": None,
                "flare_ratio": None,
                "min_angle": self.min_angle,
                "max_angle": self.max_angle,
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

        # Form is judged during a repetition only, not while resting or walking about.
        curling = self.phase != "extended"
        # 1. Backward Trunk Lean
        trunk_lean = calc_trunk_lean(l_shoulder, r_shoulder, l_hip, r_hip)
        if joints.has_required("left_shoulder", "right_shoulder", "left_hip", "right_hip", min_conf=self.min_conf):
            raw_trunk = curling and trunk_lean is not None and trunk_lean > self.backward_lean_threshold_deg
            debounced_trunk: Optional[bool] = self.trunk_filter.update(raw_trunk, timestamp_sec=timestamp_sec)
        else:
            debounced_trunk = None
            self.trunk_filter.reset()

        # 2. Elbow Flare: how far the elbow of a bending arm is out to the side, relative to the upper arm
        shoulder, elbow = (l_shoulder, l_elbow) if arm is self.arms.limbs["left"] else (r_shoulder, r_elbow)
        length = max([math.dist(shoulder, elbow), *(UPPER_ARM * trunk for _, _, trunk in place.values())])
        flare_ratio = abs(elbow[0] - shoulder[0]) / length
        debounced_flare: Optional[bool] = self.flare_filter.update(
            curling and flare_ratio > self.elbow_flare_ratio_threshold, timestamp_sec=timestamp_sec)

        self.compensations = {
            "backward_trunk_lean": debounced_trunk,
            "elbow_flare": debounced_flare,
        }

        self.metrics = {
            "elbow_angle_deg": self.current_rom_deg,
            "trunk_lean_deg": trunk_lean,
            "flare_ratio": flare_ratio,
            "min_angle": self.min_angle,
            "max_angle": self.max_angle,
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
                if debounced_trunk is True:
                    score -= 20.0
                if debounced_flare is True:
                    score -= 15.0
                self.score = max(0.0, min(100.0, score))
            else:
                self.status = "NORMAL"
                self.score = 100.0

        # Feedback generation
        feedback_list = FeedbackList()
        if debounced_trunk is True:
            feedback_list.append("收紧核心，避免身体后仰借力 / Keep core tight, avoid leaning back to swing")
        if debounced_flare is True:
            feedback_list.append("大臂贴紧身体，避免肘部外展 / Keep elbows pinned to your side, avoid flaring")

        if not feedback_list:
            if has_none:
                feedback_list.append("部分代偿关节受阻或未检测，无法完整评估动作质量 / Compensation joints occluded or undetected, unable to fully evaluate form")
            elif self.phase == "extended":
                if self.reps > 0:
                    feedback_list.append("动作标准，继续保持 / Great form, keep it up!")
                else:
                    feedback_list.append("手臂伸直，准备弯举 / Arm extended, ready to curl")
            elif self.phase == "flexing":
                feedback_list.append("屈肘上举，保持大臂稳定 / Curl upward, keep upper arm steady")
            elif self.phase == "peak":
                feedback_list.append("顶峰收缩，感受二头肌发力 / Squeeze bicep at peak")
            elif self.phase == "extending":
                feedback_list.append("离心控制，缓慢下放 / Lower with control, don't drop weight")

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


__all__ = ["BicepCurlTracker"]
