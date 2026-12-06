"""Seated Knee Extension rehabilitation exercise tracker."""
from __future__ import annotations

import math
from typing import Any, Optional

try:
    from ..kinematics import (
        DebounceFilter,
        calc_knee_flexion,
        calc_trunk_lean,
    )
    from ..topology import PoseJoints
except (ImportError, ValueError):
    from kinematics import (
        DebounceFilter,
        calc_knee_flexion,
        calc_trunk_lean,
    )
    from topology import PoseJoints

from .base import BaseExerciseTracker, ExerciseResult, FeedbackList


class SeatedKneeExtensionTracker(BaseExerciseTracker):
    """Tracks seated knee extension for quadriceps strengthening and knee osteoarthritis rehab.

    Stages / Phases:
        - seated_90: knee flexion angle < 105° (at rest ~90°)
        - extending: 105° <= angle < 160°
        - peak_hold: angle >= 160° (terminal extension ~170°)
        - lowering: returning towards 90°; crossing < 110° triggers repetition count increment.

    Clinical Compensations:
        - incomplete_extension: failing to achieve >= target_extension_deg before lowering
        - trunk_recline: leaning backwards > 20° to leverage gravity / momentum (via calc_trunk_lean)
    """

    def __init__(self,
                 debounce_frames: int = 1,
                 target_extension_deg: float = 150.0,
                 recline_threshold_deg: float = 20.0,
                 side: str = "auto",
                 min_conf: float = 0.4) -> None:
        super().__init__(exercise_name="seated_knee_extension", debounce_frames=debounce_frames, min_conf=min_conf)
        self.target_extension_deg = float(target_extension_deg)
        self.recline_threshold_deg = float(recline_threshold_deg)
        self.side = side.lower()

        # Stage debouncer
        self.stage_filter = DebounceFilter(trigger_frames=self.debounce_frames, recovery_frames=1)
        self._last_candidate: Optional[str] = None

        # Compensation debouncers
        self.recline_filter = DebounceFilter(trigger_frames=self.debounce_frames, recovery_frames=self.debounce_frames)
        self.incomplete_filter = DebounceFilter(trigger_frames=self.debounce_frames, recovery_frames=self.debounce_frames)

        self.reset()

    def reset(self) -> None:
        """Reset internal counters, filters, and state machine."""
        self.reps = 0
        self.phase = "seated_90"
        self.current_rom_deg = 90.0
        self.min_angle = 90.0
        self.max_angle = 90.0
        self.peak_rom_deg = 0.0
        self.valid = False
        self.status = "UNKNOWN"
        self.score = 100.0
        self.compensations = {
            "incomplete_extension": None,
            "trunk_recline": None,
        }
        self.metrics = {
            "knee_angle_deg": None,
            "trunk_recline_deg": None,
            "target_extension_deg": self.target_extension_deg,
            "min_angle": 90.0,
            "max_angle": 90.0,
        }
        self.feedback = FeedbackList(["坐姿端正，准备伸膝 / Seated upright, ready to extend knee"])
        self._manual_active_comps = None
        self._last_candidate = None

        self.stage_filter.reset()
        self.recline_filter.reset()
        self.incomplete_filter.reset()

    def _determine_candidate_stage(self, angle: float) -> str:
        """Determine movement stage based on current knee extension angle and state."""
        if self.phase == "seated_90":
            if angle >= 105.0:
                return "extending"
            return "seated_90"
        elif self.phase == "extending":
            if angle >= 160.0:
                return "peak_hold"
            elif (self.max_angle - angle) > 8.0 and self.max_angle > 105.0:
                return "lowering"
            elif angle < 105.0:
                return "seated_90"
            return "extending"
        elif self.phase == "peak_hold":
            if angle < 155.0:
                return "lowering"
            return "peak_hold"
        elif self.phase == "lowering":
            if angle >= 160.0:
                return "peak_hold"
            elif angle < 110.0:
                return "seated_90"
            return "lowering"
        return "seated_90"

    def update(self, keypoints: Any, timestamp_sec: Optional[float] = None) -> ExerciseResult:
        """Process keypoints for current frame and update knee extension tracking state."""
        joints = PoseJoints.from_pose(keypoints, min_conf=self.min_conf)

        # Validate required anatomical landmarks
        has_left_leg = joints.has_required("left_hip", "left_knee", "left_ankle", min_conf=self.min_conf)
        has_right_leg = joints.has_required("right_hip", "right_knee", "right_ankle", min_conf=self.min_conf)

        valid = False
        if self.side == "left":
            valid = has_left_leg
        elif self.side == "right":
            valid = has_right_leg
        else:  # auto
            valid = has_left_leg or has_right_leg

        if not valid:
            self.valid = False
            self.status = "INVALID"
            self.score = None
            self.current_rom_deg = None
            self.stage_filter.reset()
            self._last_candidate = None
            self.recline_filter.reset()
            self.incomplete_filter.reset()
            self.compensations = {
                "incomplete_extension": None,
                "trunk_recline": None,
            }
            self.metrics = {
                "knee_angle_deg": None,
                "trunk_recline_deg": None,
                "target_extension_deg": self.target_extension_deg,
                "min_angle": self.min_angle,
                "max_angle": self.max_angle,
            }
            self.feedback = FeedbackList(["缺少下肢关键点，无法评估伸膝动作 / Missing lower-body keypoints, unable to evaluate knee extension"])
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
        l_knee = joints.get_2d("left_knee", self.min_conf)
        r_knee = joints.get_2d("right_knee", self.min_conf)
        l_ankle = joints.get_2d("left_ankle", self.min_conf)
        r_ankle = joints.get_2d("right_ankle", self.min_conf)
        l_shoulder = joints.get_2d("left_shoulder", self.min_conf)
        r_shoulder = joints.get_2d("right_shoulder", self.min_conf)

        # Compute knee flexion/extension angles
        l_knee_angle = calc_knee_flexion(l_hip, l_knee, l_ankle)
        r_knee_angle = calc_knee_flexion(r_hip, r_knee, r_ankle)

        # Select active leg
        if self.side == "left":
            knee_angle = l_knee_angle
        elif self.side == "right":
            knee_angle = r_knee_angle
        else:  # auto: pick leg with larger extension angle
            if l_knee_angle is not None and r_knee_angle is not None:
                knee_angle = max(l_knee_angle, r_knee_angle)
            elif l_knee_angle is not None:
                knee_angle = l_knee_angle
            elif r_knee_angle is not None:
                knee_angle = r_knee_angle
            else:
                knee_angle = None

        if knee_angle is not None and math.isfinite(knee_angle):
            self.current_rom_deg = float(knee_angle)

            # Update rep min/max angles
            if self.phase == "seated_90":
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
                    if self.phase == "lowering" and candidate_stage == "seated_90":
                        self.reps += 1
                        self.peak_rom_deg = max(0.0, self.max_angle - self.min_angle)
                    self.phase = candidate_stage
                    self.stage_filter.reset()
                    self._last_candidate = None
                    if candidate_stage == "extending":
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
            self.incomplete_filter.reset()
            self.recline_filter.reset()
            self.compensations = {
                "incomplete_extension": None,
                "trunk_recline": None,
            }
            self.metrics = {
                "knee_angle_deg": None,
                "trunk_recline_deg": None,
                "target_extension_deg": self.target_extension_deg,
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
        # 1. Incomplete Extension: lowering without reaching target ROM
        raw_incomplete = False
        if self.phase == "lowering" and self.max_angle < self.target_extension_deg:
            raw_incomplete = True
        debounced_incomplete: Optional[bool] = self.incomplete_filter.update(raw_incomplete, timestamp_sec=timestamp_sec)

        # 2. Trunk Recline (leaning back)
        can_calc_recline = joints.has_required("left_shoulder", "right_shoulder", "left_hip", "right_hip", min_conf=self.min_conf)
        if can_calc_recline:
            trunk_lean = calc_trunk_lean(l_shoulder, r_shoulder, l_hip, r_hip)
            raw_recline = (trunk_lean is not None and trunk_lean > self.recline_threshold_deg)
            debounced_recline: Optional[bool] = self.recline_filter.update(raw_recline, timestamp_sec=timestamp_sec)
        else:
            trunk_lean = None
            debounced_recline = None
            self.recline_filter.reset()

        self.compensations = {
            "incomplete_extension": debounced_incomplete,
            "trunk_recline": debounced_recline,
        }

        self.metrics = {
            "knee_angle_deg": self.current_rom_deg,
            "trunk_recline_deg": trunk_lean,
            "target_extension_deg": self.target_extension_deg,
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
                if debounced_incomplete is True:
                    score -= 25.0
                if debounced_recline is True:
                    score -= 20.0
                self.score = max(0.0, min(100.0, score))
            else:
                self.status = "NORMAL"
                self.score = 100.0

        # Feedback generation
        feedback_list = FeedbackList()
        if debounced_incomplete is True:
            feedback_list.append("尽量完全伸直膝关节 / Extend your knee fully to reach target ROM")
        if debounced_recline is True:
            feedback_list.append("坐姿挺直，避免身体后仰借力 / Sit upright, avoid reclining your trunk")

        if not feedback_list:
            if has_none:
                feedback_list.append("部分代偿关节受阻或未检测，无法完整评估动作质量 / Compensation joints occluded or undetected, unable to fully evaluate form")
            elif self.phase == "seated_90":
                if self.reps > 0:
                    feedback_list.append("动作标准，继续保持 / Great form, keep it up!")
                else:
                    feedback_list.append("坐姿端正，准备伸膝 / Seated upright, ready to extend knee")
            elif self.phase == "extending":
                feedback_list.append("缓慢抬起小腿，向前伸展 / Slowly extend lower leg forward")
            elif self.phase == "peak_hold":
                feedback_list.append("保持膝关节伸直，收紧股四头肌 / Hold extension, tighten quadriceps")
            elif self.phase == "lowering":
                feedback_list.append("缓慢匀速下放小腿 / Slowly lower leg back to 90 degrees")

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


__all__ = ["SeatedKneeExtensionTracker"]
