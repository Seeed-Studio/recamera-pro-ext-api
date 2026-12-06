"""Squat / Sit-to-Stand rehabilitation exercise tracker."""
from __future__ import annotations

import math
from typing import Any, Optional

try:
    from ..kinematics import (
        DebounceFilter,
        calc_knee_flexion,
        calc_knee_valgus,
        calc_trunk_lean,
    )
    from ..topology import PoseJoints
except (ImportError, ValueError):
    from kinematics import (
        DebounceFilter,
        calc_knee_flexion,
        calc_knee_valgus,
        calc_trunk_lean,
    )
    from topology import PoseJoints

from .base import BaseExerciseTracker, ExerciseResult, FeedbackList


class SquatRehabTracker(BaseExerciseTracker):
    """Tracks squat / sit-to-stand rehabilitation exercises and clinical compensations.

    Stages / Phases:
        - standing: knee flexion angle > 160°
        - descent: 100° < angle <= 160°
        - bottom: angle <= 100°
        - ascent: angle rising from bottom to > 155° -> triggers count increment.

    Clinical Compensations:
        - knee_valgus: dynamic inward knee collapse (via calc_knee_valgus)
        - excessive_trunk_lean: torso lean angle > 45° (via calc_trunk_lean)
        - heel_lift: heels rising relative to toes/ankles (if 33 points present)
        - asymmetric_loading: left and right knee angle difference > 18°
    """

    def __init__(self,
                 debounce_frames: int = 1,
                 valgus_threshold_deg: float = 10.0,
                 trunk_lean_threshold_deg: float = 45.0,
                 asym_threshold_deg: float = 18.0,
                 side: str = "auto",
                 min_conf: float = 0.4) -> None:
        super().__init__(exercise_name="squat", debounce_frames=debounce_frames, min_conf=min_conf)
        self.valgus_threshold_deg = float(valgus_threshold_deg)
        self.trunk_lean_threshold_deg = float(trunk_lean_threshold_deg)
        self.asym_threshold_deg = float(asym_threshold_deg)
        self.side = side.lower()

        # Stage debouncer
        self.stage_filter = DebounceFilter(trigger_frames=self.debounce_frames, recovery_frames=1)
        self._last_candidate: Optional[str] = None

        # Compensation debouncers
        self.valgus_filter = DebounceFilter(trigger_frames=self.debounce_frames, recovery_frames=self.debounce_frames)
        self.trunk_filter = DebounceFilter(trigger_frames=self.debounce_frames, recovery_frames=self.debounce_frames)
        self.heel_filter = DebounceFilter(trigger_frames=self.debounce_frames, recovery_frames=self.debounce_frames)
        self.asym_filter = DebounceFilter(trigger_frames=self.debounce_frames, recovery_frames=self.debounce_frames)

        self.reset()

    def reset(self) -> None:
        """Reset internal counters, filters, and state machine."""
        self.reps = 0
        self.phase = "standing"
        self.current_rom_deg = 180.0
        self.min_angle = 180.0
        self.max_angle = 180.0
        self.peak_rom_deg = 0.0
        self.valid = False
        self.status = "UNKNOWN"
        self.score = 100.0
        self.compensations = {
            "knee_valgus": None,
            "excessive_trunk_lean": None,
            "heel_lift": None,
            "asymmetric_loading": None,
        }
        self.metrics = {
            "knee_angle_deg": None,
            "trunk_lean_deg": None,
            "valgus_deg": None,
            "asym_deg": None,
            "min_angle": 180.0,
            "max_angle": 180.0,
        }
        self.feedback = FeedbackList(["准备下蹲 / Ready to squat"])
        self._manual_active_comps = None
        self._last_candidate = None

        self.stage_filter.reset()
        self.valgus_filter.reset()
        self.trunk_filter.reset()
        self.heel_filter.reset()
        self.asym_filter.reset()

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

    def update(self, keypoints: Any, timestamp_sec: Optional[float] = None) -> ExerciseResult:
        """Process keypoints for current frame and update squat tracking state."""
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
            self.valgus_filter.reset()
            self.trunk_filter.reset()
            self.heel_filter.reset()
            self.asym_filter.reset()
            self.compensations = {
                "knee_valgus": None,
                "excessive_trunk_lean": None,
                "heel_lift": None,
                "asymmetric_loading": None,
            }
            self.metrics = {
                "knee_angle_deg": None,
                "trunk_lean_deg": None,
                "valgus_deg": None,
                "asym_deg": None,
                "min_angle": self.min_angle,
                "max_angle": self.max_angle,
            }
            self.feedback = FeedbackList(["缺少下肢关键点，无法评估动作 / Missing lower-body keypoints, unable to evaluate"])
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
        l_heel = joints.get_2d("left_heel", self.min_conf)
        r_heel = joints.get_2d("right_heel", self.min_conf)
        l_toe = joints.get_2d("left_foot_index", self.min_conf)
        r_toe = joints.get_2d("right_foot_index", self.min_conf)

        # Compute knee angles
        l_knee_flex = calc_knee_flexion(l_hip, l_knee, l_ankle)
        r_knee_flex = calc_knee_flexion(r_hip, r_knee, r_ankle)

        # Select primary angle
        if self.side == "left":
            knee_angle = l_knee_flex
        elif self.side == "right":
            knee_angle = r_knee_flex
        else:  # auto
            if l_knee_flex is not None and r_knee_flex is not None:
                knee_angle = (l_knee_flex + r_knee_flex) / 2.0
            elif l_knee_flex is not None:
                knee_angle = l_knee_flex
            elif r_knee_flex is not None:
                knee_angle = r_knee_flex
            else:
                knee_angle = None

        if knee_angle is not None and math.isfinite(knee_angle):
            self.current_rom_deg = float(knee_angle)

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
        else:
            self.current_rom_deg = None
            self.stage_filter.reset()
            self._last_candidate = None
            self.valid = False
            self.status = "INVALID"
            self.score = None
            self.valgus_filter.reset()
            self.trunk_filter.reset()
            self.heel_filter.reset()
            self.asym_filter.reset()
            self.compensations = {
                "knee_valgus": None,
                "excessive_trunk_lean": None,
                "heel_lift": None,
                "asymmetric_loading": None,
            }
            self.metrics = {
                "knee_angle_deg": None,
                "trunk_lean_deg": None,
                "valgus_deg": None,
                "asym_deg": None,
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
        # 1. Knee Valgus
        valgus_l = calc_knee_valgus(l_hip, l_knee, l_ankle, is_left=True)
        valgus_r = calc_knee_valgus(r_hip, r_knee, r_ankle, is_left=False)
        valgus_bi = calc_knee_valgus(l_knee, r_knee, l_ankle, r_ankle)

        can_calc_valgus = any(v is not None for v in (valgus_l, valgus_r, valgus_bi))
        if can_calc_valgus:
            raw_valgus = False
            if valgus_l is not None and valgus_l > self.valgus_threshold_deg:
                raw_valgus = True
            elif valgus_r is not None and valgus_r > self.valgus_threshold_deg:
                raw_valgus = True
            elif valgus_bi is not None and valgus_bi > self.valgus_threshold_deg:
                raw_valgus = True
            debounced_valgus: Optional[bool] = self.valgus_filter.update(raw_valgus, timestamp_sec=timestamp_sec)
        else:
            debounced_valgus = None
            self.valgus_filter.reset()

        # 2. Excessive Trunk Lean
        can_calc_trunk = joints.has_required("left_shoulder", "right_shoulder", "left_hip", "right_hip", min_conf=self.min_conf)
        if can_calc_trunk:
            trunk_lean = calc_trunk_lean(l_shoulder, r_shoulder, l_hip, r_hip)
            raw_trunk = (trunk_lean is not None and trunk_lean > self.trunk_lean_threshold_deg)
            debounced_trunk: Optional[bool] = self.trunk_filter.update(raw_trunk, timestamp_sec=timestamp_sec)
        else:
            trunk_lean = None
            debounced_trunk = None
            self.trunk_filter.reset()

        # 3. Heel Lift (requires heel and toe landmarks)
        can_calc_heel = (l_heel is not None and l_toe is not None) or (r_heel is not None and r_toe is not None)
        if can_calc_heel:
            raw_heel = False
            if l_heel is not None and l_toe is not None:
                if (l_toe[1] - l_heel[1]) > 15.0:
                    raw_heel = True
            if r_heel is not None and r_toe is not None:
                if (r_toe[1] - r_heel[1]) > 15.0:
                    raw_heel = True
            debounced_heel: Optional[bool] = self.heel_filter.update(raw_heel, timestamp_sec=timestamp_sec)
        else:
            debounced_heel = None
            self.heel_filter.reset()

        # 4. Asymmetric Loading (requires both knees)
        if l_knee_flex is not None and r_knee_flex is not None:
            asym_deg = abs(l_knee_flex - r_knee_flex)
            raw_asym = (asym_deg > self.asym_threshold_deg)
            debounced_asym: Optional[bool] = self.asym_filter.update(raw_asym, timestamp_sec=timestamp_sec)
        else:
            asym_deg = None
            debounced_asym = None
            self.asym_filter.reset()

        self.compensations = {
            "knee_valgus": debounced_valgus,
            "excessive_trunk_lean": debounced_trunk,
            "heel_lift": debounced_heel,
            "asymmetric_loading": debounced_asym,
        }

        self.metrics = {
            "knee_angle_deg": self.current_rom_deg,
            "trunk_lean_deg": trunk_lean,
            "valgus_deg": valgus_bi or valgus_l or valgus_r,
            "asym_deg": asym_deg,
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
                if debounced_valgus is True:
                    score -= 20.0
                if debounced_trunk is True:
                    score -= 15.0
                if debounced_heel is True:
                    score -= 15.0
                if debounced_asym is True:
                    score -= 15.0
                self.score = max(0.0, min(100.0, score))
            else:
                self.status = "NORMAL"
                self.score = 100.0

        # Feedback generation
        feedback_list = FeedbackList()
        if debounced_valgus is True:
            feedback_list.append("注意膝盖不要内扣 / Keep knees aligned with toes")
        if debounced_trunk is True:
            feedback_list.append("身体挺直，避免过度前倾 / Keep torso upright, avoid excessive forward lean")
        if debounced_heel is True:
            feedback_list.append("脚后跟紧贴地面，避免脚跟抬起 / Keep heels flat on the floor")
        if debounced_asym is True:
            feedback_list.append("双腿均匀发力，避免左右受力不均 / Distribute weight evenly between both legs")

        if not feedback_list:
            if has_none:
                feedback_list.append("部分代偿关节受阻或未检测，无法完整评估动作质量 / Compensation joints occluded or undetected, unable to fully evaluate form")
            elif self.phase == "standing":
                if self.reps > 0:
                    feedback_list.append("动作标准，继续保持 / Great form, keep it up!")
                else:
                    feedback_list.append("准备下蹲 / Ready to squat")
            elif self.phase == "descent":
                feedback_list.append("缓慢下蹲，控制节奏 / Lower down with control")
            elif self.phase == "bottom":
                feedback_list.append("蹲至最低点，保持核心收紧 / Hold at bottom, core tight")
            elif self.phase == "ascent":
                feedback_list.append("发力起身，站直身体 / Drive up to standing")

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


__all__ = ["SquatRehabTracker"]
