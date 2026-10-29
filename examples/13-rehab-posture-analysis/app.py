#!/usr/bin/env python3
"""rehab-posture-analysis -- Realtime rehabilitation kinematics and compensation tracking.

Monitors joint angles (elbow flexion, knee flexion, shoulder abduction) and detects
compensatory movements (shoulder shrug, trunk lean) with 3-frame debouncing.
Visualizes quantified metrics and highlighted skeletal topology via Result Hub v2 geometry[].
"""
from __future__ import annotations

import argparse
import math
import os
import sys
from typing import Any, Mapping, Optional, Sequence, Tuple

# Ensure project root is available on sys.path for kit imports
HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(os.path.dirname(HERE))
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)

from kit.app import App, run_app
from kit.geometry import GeometryBuilder

try:
    from kinematics import (
        COCO_L_ANKLE,
        COCO_L_EAR,
        COCO_L_ELBOW,
        COCO_L_EYE,
        COCO_L_HIP,
        COCO_L_KNEE,
        COCO_L_SHOULDER,
        COCO_L_WRIST,
        COCO_NOSE,
        COCO_R_ANKLE,
        COCO_R_EAR,
        COCO_R_ELBOW,
        COCO_R_EYE,
        COCO_R_HIP,
        COCO_R_KNEE,
        COCO_R_SHOULDER,
        COCO_R_WRIST,
        RehabKinematicsAnalyzer,
    )
    from renderer import RehabGeometryRenderer
except ImportError:
    from .kinematics import (
        COCO_L_ANKLE,
        COCO_L_EAR,
        COCO_L_ELBOW,
        COCO_L_EYE,
        COCO_L_HIP,
        COCO_L_KNEE,
        COCO_L_SHOULDER,
        COCO_L_WRIST,
        COCO_NOSE,
        COCO_R_ANKLE,
        COCO_R_EAR,
        COCO_R_ELBOW,
        COCO_R_EYE,
        COCO_R_HIP,
        COCO_R_KNEE,
        COCO_R_SHOULDER,
        COCO_R_WRIST,
        RehabKinematicsAnalyzer,
    )
    from .renderer import RehabGeometryRenderer


class RehabPostureAnalysisApp(App):
    """Rehabilitation posture analysis app with dual real-frame and simulation modes."""

    id = "rehab-posture-analysis"
    name = "Rehab Posture Analysis"
    owns_loop = True
    needs_model = False  # Pure Python kinematics on geometry overlay; optional pose model

    def setup(self, config: Optional[Mapping[str, Any]] = None) -> None:
        super().setup(config or {})
        cfg = config or {}

        self.simulate = bool(cfg.get("simulate", True))
        self.shrug_threshold_deg = float(cfg.get("shrug_threshold_deg", 10.0))
        self.trunk_lean_threshold_deg = float(cfg.get("trunk_lean_threshold_deg", 12.0))
        self.debounce_frames = int(cfg.get("debounce_frames", 3))
        self.min_conf = float(cfg.get("min_conf", 0.4))
        self.exercise_name = str(cfg.get("exercise_name", "Shoulder Abduction"))

        self.analyzer = RehabKinematicsAnalyzer(
            shrug_threshold_deg=self.shrug_threshold_deg,
            trunk_lean_threshold_deg=self.trunk_lean_threshold_deg,
            debounce_frames=self.debounce_frames,
            min_conf=self.min_conf,
        )
        self.renderer = RehabGeometryRenderer()
        self._frame_no = 0

    @property
    def shrug_threshold(self) -> float:
        return self.shrug_threshold_deg

    @shrug_threshold.setter
    def shrug_threshold(self, v: float) -> None:
        self.shrug_threshold_deg = float(v)

    @property
    def trunk_lean_threshold(self) -> float:
        return self.trunk_lean_threshold_deg

    @trunk_lean_threshold.setter
    def trunk_lean_threshold(self, v: float) -> None:
        self.trunk_lean_threshold_deg = float(v)

    def on_params_changed(self, changed: Any) -> None:
        """Synchronize live updated configuration parameters to analyzer and local state."""
        if isinstance(changed, dict):
            for k, v in changed.items():
                if hasattr(self, k):
                    setattr(self, k, v)
        if hasattr(self, "analyzer") and self.analyzer is not None:
            self.analyzer.update_params(
                shrug_threshold_deg=self.shrug_threshold_deg,
                trunk_lean_threshold_deg=self.trunk_lean_threshold_deg,
                debounce_frames=self.debounce_frames,
                min_conf=self.min_conf,
            )

    def step(self, pose_dict: Any, frame_size: Tuple[int, int] = (1280, 720)) -> dict[str, Any]:
        """Perform one step of kinematics analysis and overlay geometry generation.

        Args:
            pose_dict: Dictionary or sequence containing COCO-17 keypoints.
            frame_size: (w, h) in pixels.

        Returns:
            dict containing:
                - 'analysis': Complete kinematics analysis output
                - 'geometry': kit.geometry.GeometryBuilder ready for emit
                - 'status': "NORMAL" | "COMPENSATION DETECTED" | "UNKNOWN"
                - 'angles': Joint angles dict
                - 'compensations': Debounced compensations dict
        """
        analysis = self.analyzer.analyze(pose_dict)
        geometry = self.renderer.render(analysis, frame_size=frame_size, exercise_name=self.exercise_name)
        return {
            "analysis": analysis,
            "geometry": geometry,
            "status": analysis["status"],
            "angles": analysis["angles"],
            "compensations": analysis["compensations"],
        }

    def _generate_simulated_pose(self, frame_idx: int, total_frames: int = 60,
                                w: int = 1280, h: int = 720) -> list[list[float]]:
        """Generate a simulated kinematic rehabilitation movement sequence.

        Demonstrates:
          - Upright human body positioned in camera view
          - Left arm abduction movement: 0° -> ~90° -> 0°
          - Intentional shoulder elevation compensation (shrug > 10°) occurring
            mid-movement (frames 20..35), triggering 3-frame debounce and subsequent recovery.
          - Mild trunk lean compensation (> 12°) during late movement (frames 42..52).
        """
        cx = 0.35 * w
        top_y = 0.15 * h
        torso_h = 0.60 * h

        period = max(1, int(total_frames))
        cycle_idx = int(frame_idx) % period
        rel_pos = cycle_idx / period

        # Introduce shoulder shrug between 30% and 55% of sequence (tilt ~ 15° > 10°)
        shrug_offset = 0.0
        if 0.30 <= rel_pos <= 0.55:
            shrug_offset = -0.08 * torso_h  # elevate left shoulder upward (smaller y)

        # Introduce trunk lean between 65% and 85% of sequence (lean ~ 15° > 12°)
        trunk_lean_offset_x = 0.0
        if 0.65 <= rel_pos <= 0.85:
            trunk_lean_offset_x = 0.08 * torso_h

        # Arm abduction angle progress
        abd_rad = math.sin(rel_pos * math.pi) * (math.pi / 2.0)  # 0 to 90 deg

        # Base keypoint positions
        l_sh_x, l_sh_y = cx - 0.15 * torso_h + trunk_lean_offset_x, top_y + 0.20 * torso_h + shrug_offset
        r_sh_x, r_sh_y = cx + 0.15 * torso_h + trunk_lean_offset_x, top_y + 0.20 * torso_h

        l_hip_x, l_hip_y = cx - 0.10 * torso_h, top_y + 0.55 * torso_h
        r_hip_x, r_hip_y = cx + 0.10 * torso_h, top_y + 0.55 * torso_h

        # Left arm moving sideways (abduction)
        upper_arm_len = 0.20 * torso_h
        forearm_len = 0.20 * torso_h
        l_elb_x = l_sh_x - upper_arm_len * math.sin(abd_rad)
        l_elb_y = l_sh_y + upper_arm_len * math.cos(abd_rad)
        l_wri_x = l_elb_x - forearm_len * math.sin(abd_rad)
        l_wri_y = l_elb_y + forearm_len * math.cos(abd_rad)

        # Right arm resting straight down
        r_elb_x, r_elb_y = r_sh_x, r_sh_y + upper_arm_len
        r_wri_x, r_wri_y = r_sh_x, r_elb_y + forearm_len

        # Legs straight down
        l_knee_x, l_knee_y = l_hip_x, l_hip_y + 0.22 * torso_h
        r_knee_x, r_knee_y = r_hip_x, r_hip_y + 0.22 * torso_h
        l_ank_x, l_ank_y = l_knee_x, l_knee_y + 0.22 * torso_h
        r_ank_x, r_ank_y = r_knee_x, r_knee_y + 0.22 * torso_h

        # Head points
        nose_x, nose_y = cx + trunk_lean_offset_x, top_y + 0.08 * torso_h
        l_eye_x, l_eye_y = cx - 0.03 * torso_h + trunk_lean_offset_x, top_y + 0.06 * torso_h
        r_eye_x, r_eye_y = cx + 0.03 * torso_h + trunk_lean_offset_x, top_y + 0.06 * torso_h
        l_ear_x, l_ear_y = cx - 0.06 * torso_h + trunk_lean_offset_x, top_y + 0.07 * torso_h
        r_ear_x, r_ear_y = cx + 0.06 * torso_h + trunk_lean_offset_x, top_y + 0.07 * torso_h

        points = [
            [nose_x, nose_y, 0.95],
            [l_eye_x, l_eye_y, 0.95], [r_eye_x, r_eye_y, 0.95],
            [l_ear_x, l_ear_y, 0.95], [r_ear_x, r_ear_y, 0.95],
            [l_sh_x, l_sh_y, 0.95], [r_sh_x, r_sh_y, 0.95],
            [l_elb_x, l_elb_y, 0.95], [r_elb_x, r_elb_y, 0.95],
            [l_wri_x, l_wri_y, 0.95], [r_wri_x, r_wri_y, 0.95],
            [l_hip_x, l_hip_y, 0.95], [r_hip_x, r_hip_y, 0.95],
            [l_knee_x, l_knee_y, 0.95], [r_knee_x, r_knee_y, 0.95],
            [l_ank_x, l_ank_y, 0.95], [r_ank_x, r_ank_y, 0.95],
        ]
        return points

    generate_simulated_pose = _generate_simulated_pose

    def run(self) -> None:
        """Standard live camera frame loop with single-frame exception isolation."""
        for frame in self.frames():
            try:
                self._frame_no += 1
                w, h = int(frame.w), int(frame.h)
                if self.simulate:
                    pose_dict = self._generate_simulated_pose(self._frame_no, total_frames=120, w=w, h=h)
                elif hasattr(self.models, "pose"):
                    x = self.pre(frame)
                    outs = self.models.pose.infer(x)
                    try:
                        from kit.runtime.postprocess import pose as pose_post
                        results = pose_post.postprocess(
                            outs,
                            getattr(x, "info", None),
                            conf_thres=self.min_conf,
                        )
                        pose_dict = results[0]["keypoints"] if results else None
                    except Exception as p_err:
                        print(f"[{self.id}] pose postprocess error: {p_err}", flush=True)
                        pose_dict = None
                else:
                    pose_dict = None

                step_res = self.step(pose_dict, frame_size=(w, h))
                self.emit([], frame.pts, geometry=step_res["geometry"])
            except Exception as exc:
                print(f"[{self.id}] frame {getattr(self, '_frame_no', '?')} error: {exc}", flush=True)
                continue

    def run_simulation(self, frames: int = 60, w: int = 1280, h: int = 720,
                       verbose: bool = True) -> list[dict[str, Any]]:
        """Run offline deterministic simulation without requiring camera hardware."""
        results = []
        for f in range(1, frames + 1):
            self._frame_no = f
            pose_dict = self.generate_simulated_pose(f, total_frames=frames, w=w, h=h)
            res = self.step(pose_dict, frame_size=(w, h))
            results.append(res)
            if verbose:
                angles = res["angles"]
                comps = res["compensations"]
                l_abd = angles["left_shoulder_abduction_deg"]
                shrug = comps["shoulder_shrug"]
                trunk = comps["trunk_lean"]
                status = res["status"]

                l_abd_str = f"{l_abd:.1f}°" if l_abd is not None else "--"
                shrug_str = "DETECTED" if shrug is True else ("NORMAL" if shrug is False else "--")
                trunk_str = "DETECTED" if trunk is True else ("NORMAL" if trunk is False else "--")
                print(f"[rehab-sim] Frame {f:03d}/{frames:03d} | L_Abd: {l_abd_str:>6} | "
                      f"Shrug: {shrug_str:<8} | Trunk: {trunk_str:<8} | Status: {status}", flush=True)
        return results


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description="Rehab Posture Analysis App")
    parser.add_argument("--frames", type=int, default=None,
                        help="Run offline simulation for N frames and exit (non-blocking for CI)")
    parser.add_argument("--w", type=int, default=1280, help="Simulation frame width")
    parser.add_argument("--h", type=int, default=720, help="Simulation frame height")
    args, unknown = parser.parse_known_args()

    app = RehabPostureAnalysisApp()
    if args.frames is not None:
        app.setup({})
        app.run_simulation(frames=args.frames, w=args.w, h=args.h, verbose=True)
        sys.exit(0)
    else:
        run_app(app, argv=unknown)
