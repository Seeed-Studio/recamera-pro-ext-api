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

from .base import BaseExerciseTracker, ExerciseResult, FeedbackList


class BicepCurlTracker(BaseExerciseTracker):
    """Tracks bicep curl / elbow flexion rehabilitation exercises and clinical compensations.

    Stages / Phases:
        - extended: elbow angle > 145°
        - flexing: 75° <= angle <= 145°
        - peak: angle < 75°
        - extending: returning towards extension; crossing > 140° triggers repetition count increment.

    Clinical Compensations:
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

        # Stage debouncer
        self.stage_filter = DebounceFilter(trigger_frames=self.debounce_frames, recovery_frames=1)
        self._last_candidate: Optional[str] = None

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
        self._last_candidate = None

        self.stage_filter.reset()
        self.trunk_filter.reset()
        self.flare_filter.reset()

    def _determine_candidate_stage(self, angle: float) -> str:
        """Determine movement stage based on current elbow flexion angle and state."""
        if self.phase == "extended":
            if angle <= 145.0:
                return "flexing"
            return "extended"
        elif self.phase == "flexing":
            if angle < 75.0:
                return "peak"
            elif angle > 155.0:
                return "extended"
            return "flexing"
        elif self.phase == "peak":
            if angle >= 75.0:
                return "extending"
            return "peak"
        elif self.phase == "extending":
            if angle < 75.0:
                return "peak"
            elif angle > 140.0:
                return "extended"
            return "extending"
        return "extended"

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
            self.stage_filter.reset()
            self._last_candidate = None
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

        # Calculate elbow flexion angles
        l_flex = calc_elbow_flexion(l_shoulder, l_elbow, l_wrist)
        r_flex = calc_elbow_flexion(r_shoulder, r_elbow, r_wrist)

        # Select active side angle and active limb points
        if self.side == "left":
            elbow_angle = l_flex
            active_shoulder = l_shoulder
            active_elbow = l_elbow
        elif self.side == "right":
            elbow_angle = r_flex
            active_shoulder = r_shoulder
            active_elbow = r_elbow
        else:  # auto: pick arm with smaller angle (more curled / active)
            if l_flex is not None and r_flex is not None:
                if l_flex < r_flex:
                    elbow_angle = l_flex
                    active_shoulder = l_shoulder
                    active_elbow = l_elbow
                else:
                    elbow_angle = r_flex
                    active_shoulder = r_shoulder
                    active_elbow = r_elbow
            elif l_flex is not None:
                elbow_angle = l_flex
                active_shoulder = l_shoulder
                active_elbow = l_elbow
            elif r_flex is not None:
                elbow_angle = r_flex
                active_shoulder = r_shoulder
                active_elbow = r_elbow
            else:
                elbow_angle = None
                active_shoulder = None
                active_elbow = None

        if elbow_angle is not None and math.isfinite(elbow_angle):
            self.current_rom_deg = float(elbow_angle)

            # Update rep min/max angles
            if self.phase == "extended":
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
                    if self.phase == "extending" and candidate_stage == "extended":
                        self.reps += 1
                        self.peak_rom_deg = max(0.0, self.max_angle - self.min_angle)
                    self.phase = candidate_stage
                    self.stage_filter.reset()
                    self._last_candidate = None
                    if candidate_stage == "flexing":
                        self.min_angle = self.current_rom_deg
                        self.max_angle = self.current_rom_deg
            else:
                self.stage_filter.reset()
                self._last_candidate = None
        else:
            self.current_rom_deg = None
            self.stage_filter.reset()
            self._last_candidate = None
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

        # Detect Compensations
        # 1. Backward Trunk Lean
        can_calc_trunk = joints.has_required("left_shoulder", "right_shoulder", "left_hip", "right_hip", min_conf=self.min_conf)
        if can_calc_trunk:
            trunk_lean = calc_trunk_lean(l_shoulder, r_shoulder, l_hip, r_hip)
            raw_trunk = (trunk_lean is not None and trunk_lean > self.backward_lean_threshold_deg)
            debounced_trunk: Optional[bool] = self.trunk_filter.update(raw_trunk, timestamp_sec=timestamp_sec)
        else:
            trunk_lean = None
            debounced_trunk = None
            self.trunk_filter.reset()

        # 2. Elbow Flare (elbow drifting lateral outward from shoulder)
        flare_ratio = None
        if active_shoulder is not None and active_elbow is not None:
            arm_len = math.hypot(active_elbow[0] - active_shoulder[0], active_elbow[1] - active_shoulder[1])
            if arm_len > 1e-4:
                flare_ratio = abs(active_elbow[0] - active_shoulder[0]) / arm_len
                raw_flare = (flare_ratio > self.elbow_flare_ratio_threshold)
                debounced_flare: Optional[bool] = self.flare_filter.update(raw_flare, timestamp_sec=timestamp_sec)
            else:
                debounced_flare = self.flare_filter.update(False, timestamp_sec=timestamp_sec)
        else:
            debounced_flare = None
            self.flare_filter.reset()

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
