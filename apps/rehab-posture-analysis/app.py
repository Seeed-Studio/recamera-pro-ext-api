#!/usr/bin/env python3
"""rehab-posture-analysis -- Realtime rehabilitation kinematics and compensation tracking.

Monitors joint angles (squat knee flexion, shoulder abduction, bicep curl, knee extension)
and detects compensatory movements with multi-frame debouncing.
Visualizes quantified metrics, reps, phase, and highlighted skeletal topology via Result Hub v2 geometry[].
"""
from __future__ import annotations

import argparse
import math
import os
import sys
import time
from typing import Any, Mapping, Optional, Sequence, Tuple

from kit.app import App, run_app
from kit.logic.tracker import Tracker, TrackerConfig

try:
    from exercises import get_exercise_tracker
    from kinematics import RehabKinematicsAnalyzer
    from pose_blazepose import BlazePose
    from renderer import RehabGeometryRenderer
    from topology import PoseJoints, BLAZEPOSE_33_INDICES
except ImportError:
    from .exercises import get_exercise_tracker
    from .kinematics import RehabKinematicsAnalyzer
    from .pose_blazepose import BlazePose
    from .renderer import RehabGeometryRenderer
    from .topology import PoseJoints, BLAZEPOSE_33_INDICES


# A new person is followed after being seen this long. A chair or a coat rack that looks like a person is found for
# a moment only. Losing the person for a few frames does not matter.
CONFIRM_S = 2.0
CONFIRM_GAP_S = 0.3


class RehabPostureAnalysisApp(App):
    """Rehabilitation posture analysis app with dual real-frame and simulation modes."""

    id = "rehab-posture-analysis"
    name = "Rehab Posture Analysis"
    owns_loop = True
    needs_model = True  # Standard declaration: kit binds pose RKNN or cvimodel when available
    model_dma_input = True

    def _load_model(self, path: str) -> Any:
        """Allow missing NPU backend only when simulation mode is enabled."""
        try:
            return super()._load_model(path)
        except Exception as exc:
            if getattr(self, "simulate", True):
                print(f"[{self.id}] NPU model load skipped in simulate mode: {exc}", flush=True)
                return None
            raise

    def setup(self, config: Optional[Mapping[str, Any]] = None) -> None:
        super().setup(config or {})
        cfg = config or {}

        self.simulate = bool(cfg.get("simulate", True))
        self.shrug_threshold_deg = float(cfg.get("shrug_threshold_deg", 10.0))
        self.trunk_lean_threshold_deg = float(cfg.get("trunk_lean_threshold_deg", 12.0))
        self.abduction_peak_threshold_deg = float(cfg.get("abduction_peak_threshold_deg", 140.0))
        self.debounce_frames = int(cfg.get("debounce_frames", 3))
        self.min_conf = float(cfg.get("min_conf", 0.4))
        self.exercise = str(cfg.get("exercise", cfg.get("exercise_name", "shoulder_abduction")))
        self.exercise_name = self.exercise

        self.analyzer = RehabKinematicsAnalyzer(
            shrug_threshold_deg=self.shrug_threshold_deg,
            trunk_lean_threshold_deg=self.trunk_lean_threshold_deg,
            debounce_frames=self.debounce_frames,
            min_conf=self.min_conf,
        )

        self._init_tracker()
        self.pose_source = self._make_pose_source()
        if self.pose_source is not None:
            self.model_frame = self.pose_source.model_frame
        self.subject_tracker = Tracker(TrackerConfig(iou_threshold=0.3))
        self._active_subject_id: Optional[int] = None
        self._candidate_id: Optional[int] = None
        self._candidate_poses: list[tuple[float, Any]] = []
        self._last_event_state: Optional[tuple] = None
        self.renderer = RehabGeometryRenderer()
        self._frame_no = 0
        self._telemetry_t = None
        self._telemetry_cpu = time.process_time()

    def _make_pose_source(self) -> Any:
        """Build the object whose people() finds the person in a frame; None without a landmark model."""
        tasks = {m.get("task") for m in (getattr(self, "_manifest", None) or {}).get("models") or ()}
        return BlazePose(self.models.detect.infer, self.models.landmark.infer) if "landmark" in tasks else None

    def _init_tracker(self) -> None:
        """Instantiate tracker corresponding to self.exercise."""
        kwargs: dict[str, Any] = {
            "debounce_frames": self.debounce_frames,
            "min_conf": self.min_conf,
        }
        ex = str(getattr(self, "exercise", "shoulder_abduction")).lower()
        if ex in ("shoulder_abduction", "shoulder", "shoulder_elevation"):
            kwargs["shrug_threshold_deg"] = self.shrug_threshold_deg
            kwargs["trunk_lean_threshold_deg"] = self.trunk_lean_threshold_deg
            kwargs["peak_threshold_deg"] = self.abduction_peak_threshold_deg

        self.tracker = get_exercise_tracker(self.exercise, **kwargs)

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
        """Synchronize live updated configuration parameters to analyzer, tracker, and local state."""
        changed_keys = set()
        if isinstance(changed, (set, list, tuple)):
            changed_keys = set(changed)
        elif isinstance(changed, Mapping):
            changed_keys = set(changed.keys())
            for k, v in changed.items():
                if hasattr(self, k):
                    setattr(self, k, v)

        if "exercise" in changed_keys or "exercise_name" in changed_keys:
            if hasattr(self, "exercise"):
                self.exercise_name = self.exercise
            self._init_tracker()
            self._candidate_poses = []

        if hasattr(self, "analyzer") and self.analyzer is not None:
            self.analyzer.update_params(
                shrug_threshold_deg=self.shrug_threshold_deg,
                trunk_lean_threshold_deg=self.trunk_lean_threshold_deg,
                debounce_frames=self.debounce_frames,
                min_conf=self.min_conf,
            )

        if hasattr(self, "tracker") and self.tracker is not None:
            tracker_kwargs: dict[str, Any] = {
                "debounce_frames": self.debounce_frames,
                "min_conf": self.min_conf,
                "shrug_threshold_deg": self.shrug_threshold_deg,
                "trunk_lean_threshold_deg": self.trunk_lean_threshold_deg,
                "peak_threshold_deg": self.abduction_peak_threshold_deg,
            }
            if isinstance(changed, Mapping):
                tracker_kwargs.update(changed)
            self.tracker.update_params(**tracker_kwargs)

    def step(self, pose_dict: Any, frame_size: Tuple[int, int] = (1280, 720)) -> dict[str, Any]:
        """Perform one step of kinematics analysis, exercise tracking, and overlay geometry generation.

        Args:
            pose_dict: Dictionary, PoseJoints, or sequence containing keypoints (17 or 33 points).
            frame_size: (w, h) in pixels.

        Returns:
            dict containing:
                - 'analysis': Complete kinematics analysis output
                - 'exercise_result': ExerciseResult from tracker
                - 'geometry': drawing primitives ready for emit
                - 'status': "NORMAL" | "COMPENSATION DETECTED" | "INVALID" | "UNKNOWN"
                - 'reps': Repetition count
                - 'phase': Movement phase
                - 'score': Form quality score (or None if invalid)
                - 'valid': Boolean keypoints validity flag
                - 'angles': Joint angles dict
                - 'compensations': Compensations dict
        """
        processing_started = time.monotonic()
        exercise_res = self.tracker.update(pose_dict)
        joints = PoseJoints.from_pose(pose_dict, min_conf=self.min_conf)
        analysis = self.analyzer.analyze(joints)
        # Publish an explicit canonical BlazePose-33 render map. The analyzer's
        # valid_points remains COCO-17 for compatibility with existing callers.
        render_points: dict[int, tuple[float, float]] = {}
        for name, idx in BLAZEPOSE_33_INDICES.items():
            point = joints.get_2d(name, min_conf=self.min_conf)
            if point is not None:
                render_points[idx] = point
        analysis["render_points"] = render_points
        analysis["topology"] = "blazepose33"
        analysis["source_topology"] = joints.topology
        now, cpu_now = time.monotonic(), time.process_time()
        elapsed = now - self._telemetry_t if self._telemetry_t is not None else None
        memory_mb = None
        try:
            # Current resident memory; ru_maxrss would be a peak, not live usage.
            with open("/proc/self/statm", encoding="ascii") as statm:
                memory_mb = int(statm.read().split()[1]) * os.sysconf("SC_PAGE_SIZE") / 1048576.0
        except (OSError, ValueError, IndexError, AttributeError):
            pass
        analysis["telemetry"] = {
            # Analysis latency excludes inference, transport and canvas paint.
            "latency_ms": (now - processing_started) * 1000.0,
            "fps": 1.0 / elapsed if elapsed and elapsed > 0 else None,
            # Process CPU utilization, 100% per fully occupied CPU core.
            "cpu_percent": max(0.0, (cpu_now - self._telemetry_cpu) / elapsed * 100.0) if elapsed and elapsed > 0 else None,
            "memory_mb": memory_mb,
        }
        self._telemetry_t, self._telemetry_cpu = now, cpu_now
        analysis["exercise_result"] = exercise_res

        geometry = self.renderer.render(
            analysis,
            frame_size=frame_size,
            exercise_name=self.exercise_name,
            exercise_result=exercise_res,
        )

        status = exercise_res.status if exercise_res is not None else analysis["status"]

        return {
            "analysis": analysis,
            "exercise_result": exercise_res,
            "geometry": geometry,
            "status": status,
            "reps": exercise_res.reps,
            "phase": exercise_res.phase,
            "score": exercise_res.score,
            "valid": exercise_res.valid,
            "angles": analysis["angles"],
            "compensations": exercise_res.compensations,
        }

    def _generate_simulated_pose(self, frame_idx: int, total_frames: int = 60,
                                w: int = 1280, h: int = 720) -> list[list[float]]:
        """Generate a simulated kinematic rehabilitation movement sequence in standard BlazePose 33-point topology.

        Demonstrates:
          - Upright human body positioned in camera view
          - Left arm abduction movement: 0° -> ~90° -> 0°
          - Intentional shoulder elevation compensation (shrug > 10°) occurring
            mid-movement (frames 20..35), triggering debounce and subsequent recovery.
          - Mild trunk lean compensation (> 12°) during late movement (frames 42..52).
          - Full 33 keypoints including hands, hips, knees, ankles, heels (29/30), and toes (31/32).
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
        l_sh_x = cx - 0.15 * torso_h + trunk_lean_offset_x
        l_sh_y = top_y + 0.20 * torso_h + shrug_offset
        r_sh_x = cx + 0.15 * torso_h + trunk_lean_offset_x
        r_sh_y = top_y + 0.20 * torso_h

        l_hip_x = cx - 0.10 * torso_h
        l_hip_y = top_y + 0.55 * torso_h
        r_hip_x = cx + 0.10 * torso_h
        r_hip_y = top_y + 0.55 * torso_h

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

        # Hand endpoints (pinky, index, thumb)
        l_pinky_x, l_pinky_y = l_wri_x - 0.03 * torso_h, l_wri_y + 0.02 * torso_h
        r_pinky_x, r_pinky_y = r_wri_x + 0.03 * torso_h, r_wri_y + 0.02 * torso_h
        l_index_x, l_index_y = l_wri_x - 0.02 * torso_h, l_wri_y + 0.04 * torso_h
        r_index_x, r_index_y = r_wri_x + 0.02 * torso_h, r_wri_y + 0.04 * torso_h
        l_thumb_x, l_thumb_y = l_wri_x + 0.01 * torso_h, l_wri_y + 0.02 * torso_h
        r_thumb_x, r_thumb_y = r_wri_x - 0.01 * torso_h, r_wri_y + 0.02 * torso_h

        # Legs straight down
        l_knee_x, l_knee_y = l_hip_x, l_hip_y + 0.22 * torso_h
        r_knee_x, r_knee_y = r_hip_x, r_hip_y + 0.22 * torso_h
        l_ank_x, l_ank_y = l_knee_x, l_knee_y + 0.22 * torso_h
        r_ank_x, r_ank_y = r_knee_x, r_knee_y + 0.22 * torso_h

        # Heels and Toes (BlazePose 29..32)
        l_heel_x, l_heel_y = l_ank_x - 0.02 * torso_h, l_ank_y + 0.04 * torso_h
        r_heel_x, r_heel_y = r_ank_x + 0.02 * torso_h, r_ank_y + 0.04 * torso_h
        l_toe_x, l_toe_y = l_ank_x - 0.06 * torso_h, l_ank_y + 0.05 * torso_h
        r_toe_x, r_toe_y = r_ank_x + 0.06 * torso_h, r_ank_y + 0.05 * torso_h

        # Head / Facial landmarks (0..10)
        nose_x, nose_y = cx + trunk_lean_offset_x, top_y + 0.08 * torso_h
        l_eye_in_x, l_eye_in_y = cx - 0.02 * torso_h + trunk_lean_offset_x, top_y + 0.06 * torso_h
        l_eye_x, l_eye_y = cx - 0.03 * torso_h + trunk_lean_offset_x, top_y + 0.06 * torso_h
        l_eye_out_x, l_eye_out_y = cx - 0.04 * torso_h + trunk_lean_offset_x, top_y + 0.06 * torso_h
        r_eye_in_x, r_eye_in_y = cx + 0.02 * torso_h + trunk_lean_offset_x, top_y + 0.06 * torso_h
        r_eye_x, r_eye_y = cx + 0.03 * torso_h + trunk_lean_offset_x, top_y + 0.06 * torso_h
        r_eye_out_x, r_eye_out_y = cx + 0.04 * torso_h + trunk_lean_offset_x, top_y + 0.06 * torso_h
        l_ear_x, l_ear_y = cx - 0.06 * torso_h + trunk_lean_offset_x, top_y + 0.07 * torso_h
        r_ear_x, r_ear_y = cx + 0.06 * torso_h + trunk_lean_offset_x, top_y + 0.07 * torso_h
        m_l_x, m_l_y = cx - 0.02 * torso_h + trunk_lean_offset_x, top_y + 0.10 * torso_h
        m_r_x, m_r_y = cx + 0.02 * torso_h + trunk_lean_offset_x, top_y + 0.10 * torso_h

        # Standard MediaPipe / BlazePose 33 Keypoints Topology
        points = [
            [nose_x, nose_y, 0.95],              # 0: nose
            [l_eye_in_x, l_eye_in_y, 0.95],      # 1: left_eye_inner
            [l_eye_x, l_eye_y, 0.95],            # 2: left_eye
            [l_eye_out_x, l_eye_out_y, 0.95],    # 3: left_eye_outer
            [r_eye_in_x, r_eye_in_y, 0.95],      # 4: right_eye_inner
            [r_eye_x, r_eye_y, 0.95],            # 5: right_eye
            [r_eye_out_x, r_eye_out_y, 0.95],    # 6: right_eye_outer
            [l_ear_x, l_ear_y, 0.95],            # 7: left_ear
            [r_ear_x, r_ear_y, 0.95],            # 8: right_ear
            [m_l_x, m_l_y, 0.95],                # 9: mouth_left
            [m_r_x, m_r_y, 0.95],                # 10: mouth_right
            [l_sh_x, l_sh_y, 0.95],              # 11: left_shoulder
            [r_sh_x, r_sh_y, 0.95],              # 12: right_shoulder
            [l_elb_x, l_elb_y, 0.95],            # 13: left_elbow
            [r_elb_x, r_elb_y, 0.95],            # 14: right_elbow
            [l_wri_x, l_wri_y, 0.95],            # 15: left_wrist
            [r_wri_x, r_wri_y, 0.95],            # 16: right_wrist
            [l_pinky_x, l_pinky_y, 0.95],        # 17: left_pinky
            [r_pinky_x, r_pinky_y, 0.95],        # 18: right_pinky
            [l_index_x, l_index_y, 0.95],        # 19: left_index
            [r_index_x, r_index_y, 0.95],        # 20: right_index
            [l_thumb_x, l_thumb_y, 0.95],        # 21: left_thumb
            [r_thumb_x, r_thumb_y, 0.95],        # 22: right_thumb
            [l_hip_x, l_hip_y, 0.95],            # 23: left_hip
            [r_hip_x, r_hip_y, 0.95],            # 24: right_hip
            [l_knee_x, l_knee_y, 0.95],          # 25: left_knee
            [r_knee_x, r_knee_y, 0.95],          # 26: right_knee
            [l_ank_x, l_ank_y, 0.95],            # 27: left_ankle
            [r_ank_x, r_ank_y, 0.95],            # 28: right_ankle
            [l_heel_x, l_heel_y, 0.95],          # 29: left_heel
            [r_heel_x, r_heel_y, 0.95],          # 30: right_heel
            [l_toe_x, l_toe_y, 0.95],            # 31: left_foot_index
            [r_toe_x, r_toe_y, 0.95],            # 32: right_foot_index
        ]
        return points

    generate_simulated_pose = _generate_simulated_pose

    def _reset_subject_state(self) -> None:
        """Reset both exercise tracker and kinematics debounce state on subject change."""
        self.analyzer = RehabKinematicsAnalyzer(
            shrug_threshold_deg=self.shrug_threshold_deg,
            trunk_lean_threshold_deg=self.trunk_lean_threshold_deg,
            debounce_frames=self.debounce_frames,
            min_conf=self.min_conf,
        )
        self._init_tracker()

    def _select_tracked_subject(self, results: Sequence[Mapping[str, Any]], t: float, w: int, h: int) -> Any:
        """Return the followed person of this frame; reset exercise state on subject change."""
        dets = []
        valid_results = []
        for r in results or ():
            box = r.get("box") or r.get("bbox")
            if box is None and r.get("keypoints"):
                pts = [p for p in r["keypoints"] if len(p) >= 2]
                if pts:
                    xs = [float(p[0]) for p in pts]
                    ys = [float(p[1]) for p in pts]
                    box = [min(xs), min(ys), max(xs), max(ys)]
            if box is not None and len(box) >= 4:
                dets.append({"box": list(box[:4]), "score": float(r.get("score", 1.0))})
                valid_results.append(r)

        tracks = self.subject_tracker.update(dets, t, max(1, w), max(1, h))
        if self._active_subject_id in self.subject_tracker.removed_ids:
            self._active_subject_id = None
        seen = [tr for tr in tracks if 0 <= tr.det_index < len(valid_results)]
        if self._active_subject_id is not None:
            # While briefly occluded nobody is returned: keep the count, do not jump to a bystander.
            return next((valid_results[tr.det_index] for tr in seen if tr.track_id == self._active_subject_id), None)

        # Largest box = person closest to the camera.
        candidate = max(seen, key=lambda tr: tr.w * tr.h, default=None)
        if candidate is None:
            return None
        if (candidate.track_id != self._candidate_id or not self._candidate_poses
                or not 0 <= t - self._candidate_poses[-1][0] <= CONFIRM_GAP_S):
            self._candidate_id = candidate.track_id
            self._candidate_poses = []
        pose = valid_results[candidate.det_index]
        self._candidate_poses.append((t, pose))
        if t - self._candidate_poses[0][0] < CONFIRM_S:
            return None
        self._active_subject_id = candidate.track_id
        self._reset_subject_state()
        # Catch up, so that a movement started before the confirmation still counts.
        for _, earlier in self._candidate_poses[:-1]:
            self.tracker.update(earlier)
        self._candidate_id, self._candidate_poses = None, []
        return pose

    def _build_event(self, res: Mapping[str, Any]) -> dict[str, Any]:
        """Per-frame `rehab` event for the MQTT / HTTP / WebSocket outputs."""
        ex = res["exercise_result"]
        active = sorted(k for k, v in ex.compensations.items() if v)
        state = (ex.exercise_name, ex.reps, tuple(active))
        previous, self._last_event_state = self._last_event_state, state

        def rounded(value: Optional[float]) -> Optional[float]:
            return None if value is None else round(float(value), 1)

        return {
            "kind": "rehab",
            "exercise": ex.exercise_name,
            "reps": ex.reps,
            "phase": ex.phase,
            "status": ex.status,
            "valid": ex.valid,
            "rom_deg": rounded(ex.current_rom_deg),
            "peak_rom_deg": rounded(ex.peak_rom_deg),
            "score": rounded(ex.score),
            "compensations": active,
            # Edges bypass the output rate limit, so no rep or alert is dropped.
            "edge": previous is not None and state != previous,
        }

    def _log_transition(self, res: Mapping[str, Any]) -> None:
        """Print one line when reps, status or the active compensation set change."""
        comps = res.get("compensations") or {}
        active = sorted(k for k, v in comps.items() if v) if isinstance(comps, Mapping) else []
        key = (res.get("reps"), res.get("status"), tuple(active))
        if key == getattr(self, "_last_logged", None):
            return
        self._last_logged = key
        angles = res.get("angles") or {}
        angle_str = " ".join(f"{k}={v:.0f}" for k, v in angles.items() if isinstance(v, (int, float)))
        print(f"[{self.id}] frame={self._frame_no} exercise={self.exercise} reps={key[0]} "
              f"phase={res.get('phase')} status={key[1]} compensations={','.join(active) or '-'} "
              f"{angle_str}", flush=True)

    def run(self) -> None:
        """Standard live camera frame loop with single-frame exception isolation."""
        for frame in self.frames():
            try:
                self._frame_no += 1
                w, h = int(frame.w), int(frame.h)
                if self.simulate:
                    pose_dict = self._generate_simulated_pose(self._frame_no, total_frames=120, w=w, h=h)
                elif self.pose_source is not None:
                    results = self.pose_source.people(frame, self._active_subject_id is not None)
                    pose_dict = self._select_tracked_subject(results, frame.pts, w, h)
                else:
                    pose_dict = None

                step_res = self.step(pose_dict, frame_size=(w, h))
                self._log_transition(step_res)
                self.emit([self._build_event(step_res)], frame.pts, geometry=step_res["geometry"])
            except Exception as exc:
                print(f"[{self.id}] frame {getattr(self, '_frame_no', '?')} error: {exc}", flush=True)
                continue

    def run_simulation(self, frames: int = 60, w: int = 1280, h: int = 720,
                       verbose: bool = True) -> list[dict[str, Any]]:
        """Run offline deterministic simulation without requiring camera hardware."""
        results = []
        for f in range(1, frames + 1):
            self._frame_no = f
            pose = self.generate_simulated_pose(f, total_frames=frames, w=w, h=h)
            res = self.step(pose, frame_size=(w, h))
            results.append(res)
            if verbose:
                status = res["status"]
                reps = res.get("reps", 0)
                phase = res.get("phase", "")
                score = res.get("score")
                score_str = f"{score:.1f}" if score is not None else "--"
                print(f"[Sim Frame {f:03d}/{frames}] Phase: {phase} | Reps: {reps} | Status: {status} | Score: {score_str}")
        return results


def main(app_class: type = RehabPostureAnalysisApp) -> None:
    parser = argparse.ArgumentParser(description="Rehabilitation Posture Analysis App")
    parser.add_argument("--frames", type=int, default=None,
                        help="Run offline simulation for N frames and exit")
    parser.add_argument("--w", type=int, default=1280, help="Simulation frame width")
    parser.add_argument("--h", type=int, default=720, help="Simulation frame height")
    parser.add_argument("--exercise", type=str, default="shoulder_abduction",
                        help="Rehabilitation exercise to track (squat, shoulder_abduction, bicep_curl, knee_extension)")
    args, unknown = parser.parse_known_args()

    app = app_class()
    if args.frames is not None:
        app.setup({"exercise": args.exercise})
        app.run_simulation(frames=args.frames, w=args.w, h=args.h, verbose=True)
        sys.exit(0)
    else:
        run_app(app, argv=unknown)


if __name__ == "__main__":
    main()
