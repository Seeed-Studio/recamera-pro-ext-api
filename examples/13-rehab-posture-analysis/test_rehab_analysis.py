"""Unit tests for rehabilitation kinematics analysis, debouncing, and overlay geometry."""
from __future__ import annotations

import json
import math
import os
import sys
import pytest

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(os.path.dirname(HERE))
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)
if HERE not in sys.path:
    sys.path.insert(0, HERE)

from kit.geometry import GeometryBuilder, sanitize_geometry
from kinematics import (
    DebounceFilter,
    RehabKinematicsAnalyzer,
    calc_angle_2vec,
    calc_angle_3pt,
    calc_elbow_flexion,
    calc_knee_flexion,
    calc_shoulder_abduction,
    calc_shoulder_tilt,
    calc_trunk_lean,
    extract_point,
)
from app import RehabPostureAnalysisApp


# =========================================================================== #
# 1. Handcrafted Geometric Fixtures for Known Angles (180°, 90°, 45°, 0°)
# =========================================================================== #

def test_elbow_flexion_known_angles():
    # 180° Straight arm: shoulder=(100, 100), elbow=(100, 200), wrist=(100, 300)
    sh = (100.0, 100.0)
    el = (100.0, 200.0)
    wr_180 = (100.0, 300.0)
    assert pytest.approx(180.0, abs=1e-3) == calc_elbow_flexion(sh, el, wr_180)

    # 90° Right angle bend: wrist=(200, 200)
    wr_90 = (200.0, 200.0)
    assert pytest.approx(90.0, abs=1e-3) == calc_elbow_flexion(sh, el, wr_90)

    # 45° Acute angle: wrist=(200, 100)
    # BA=(0, -100), BC=(100, -100), dot=10000, |BA|=100, |BC|=100*sqrt(2) => cos=1/sqrt(2) => 45°
    wr_45 = (200.0, 100.0)
    assert pytest.approx(45.0, abs=1e-3) == calc_elbow_flexion(sh, el, wr_45)


def test_knee_flexion_known_angles():
    # 180° Straight leg: hip=(200, 100), knee=(200, 300), ankle=(200, 500)
    hip = (200.0, 100.0)
    knee = (200.0, 300.0)
    ank_180 = (200.0, 500.0)
    assert pytest.approx(180.0, abs=1e-3) == calc_knee_flexion(hip, knee, ank_180)

    # 90° Squat right angle: hip=(100, 300), knee=(200, 300), ankle=(200, 500)
    # BA=(-100, 0), BC=(0, 200) => dot=0 => 90°
    hip_90 = (100.0, 300.0)
    assert pytest.approx(90.0, abs=1e-3) == calc_knee_flexion(hip_90, knee, ank_180)

    # 45° Folded knee: knee=(200, 300), ankle=(200, 400), hip=(300, 400)
    # BA=(100, 100), BC=(0, 100) => dot=10000, |BA|=100*sqrt(2), |BC|=100 => cos=1/sqrt(2) => 45°
    ank_45 = (200.0, 400.0)
    hip_45 = (300.0, 400.0)
    assert pytest.approx(45.0, abs=1e-3) == calc_knee_flexion(hip_45, knee, ank_45)


def test_shoulder_abduction_known_angles():
    # Ipsilateral trunk: shoulder=(200, 200), hip=(200, 400) -> vector=(0, 200)
    sh = (200.0, 200.0)
    hip = (200.0, 400.0)

    # 0° Hanging straight down along torso: elbow=(200, 350)
    el_0 = (200.0, 350.0)
    assert pytest.approx(0.0, abs=1e-3) == calc_shoulder_abduction(hip, sh, el_0)

    # 90° Lateral raise (horizontal): elbow=(350, 200)
    el_90 = (350.0, 200.0)
    assert pytest.approx(90.0, abs=1e-3) == calc_shoulder_abduction(hip, sh, el_90)

    # 180° Fully overhead: elbow=(200, 50)
    el_180 = (200.0, 50.0)
    assert pytest.approx(180.0, abs=1e-3) == calc_shoulder_abduction(hip, sh, el_180)

    # 45° Diagonal downward: elbow=(300, 300)
    # Torso=(0, 200), Arm=(100, 100) => dot=20000, |torso|=200, |arm|=100*sqrt(2) => cos=1/sqrt(2) => 45°
    el_45 = (300.0, 300.0)
    assert pytest.approx(45.0, abs=1e-3) == calc_shoulder_abduction(hip, sh, el_45)


def test_trunk_lean_known_angles():
    # 0° Perfectly vertical: shoulder_center=(200, 100), pelvis_center=(200, 300)
    l_sh_0 = (150.0, 100.0)
    r_sh_0 = (250.0, 100.0)
    l_hip_0 = (150.0, 300.0)
    r_hip_0 = (250.0, 300.0)
    assert pytest.approx(0.0, abs=1e-3) == calc_trunk_lean(l_sh_0, r_sh_0, l_hip_0, r_hip_0)

    # 45° Lean: shoulder_center=(300, 100), pelvis_center=(200, 200)
    # Spine vector (downward): dx=-100, dy=100 => hypot=100*sqrt(2), dot with (0, 1)=100 => cos=1/sqrt(2) => 45°
    l_sh_45 = (250.0, 100.0)
    r_sh_45 = (350.0, 100.0)
    l_hip_45 = (150.0, 200.0)
    r_hip_45 = (250.0, 200.0)
    assert pytest.approx(45.0, abs=1e-3) == calc_trunk_lean(l_sh_45, r_sh_45, l_hip_45, r_hip_45)


def test_shoulder_tilt_known_angles():
    # 0° Level shoulders
    l_sh_0 = (100.0, 200.0)
    r_sh_0 = (300.0, 200.0)
    assert pytest.approx(0.0, abs=1e-3) == calc_shoulder_tilt(l_sh_0, r_sh_0)

    # 45° Tilted shoulders: dx=100, dy=100 => atan2(100, 100) = 45°
    l_sh_45 = (100.0, 100.0)
    r_sh_45 = (200.0, 200.0)
    assert pytest.approx(45.0, abs=1e-3) == calc_shoulder_tilt(l_sh_45, r_sh_45)

    # 90° Vertical shoulders: dx=0, dy=200 => atan2(200, 0) = 90°
    l_sh_90 = (100.0, 100.0)
    r_sh_90 = (100.0, 300.0)
    assert pytest.approx(90.0, abs=1e-3) == calc_shoulder_tilt(l_sh_90, r_sh_90)


# =========================================================================== #
# 2. Missing, Low Confidence, and Non-Finite Points Protection
# =========================================================================== #

def test_extract_point_protection():
    # Confidence below min_conf (0.4) -> None
    assert extract_point([[100.0, 200.0, 0.35]], 0, min_conf=0.4) is None
    # Confidence at or above threshold -> valid tuple
    assert extract_point([[100.0, 200.0, 0.40]], 0, min_conf=0.4) == (100.0, 200.0)

    # NaN / Inf coordinates -> None
    assert extract_point([[float("nan"), 200.0, 0.9]], 0) is None
    assert extract_point([[100.0, float("inf"), 0.9]], 0) is None
    assert extract_point([[100.0, 200.0, float("nan")]], 0) is None

    # Missing index / empty list -> None
    assert extract_point([], 0) is None
    assert extract_point([[100.0, 200.0]], 5) is None
    assert extract_point(None, 0) is None


def test_missing_points_propagate_none():
    # If any required point is None, angle calculation MUST return None (never 0.0 or NaN)
    valid_pt = (100.0, 200.0)
    assert calc_elbow_flexion(None, valid_pt, valid_pt) is None
    assert calc_elbow_flexion(valid_pt, None, valid_pt) is None
    assert calc_elbow_flexion(valid_pt, valid_pt, None) is None

    assert calc_knee_flexion(None, valid_pt, valid_pt) is None
    assert calc_knee_flexion(valid_pt, None, valid_pt) is None
    assert calc_knee_flexion(valid_pt, valid_pt, None) is None

    assert calc_shoulder_abduction(None, valid_pt, valid_pt) is None
    assert calc_shoulder_abduction(valid_pt, None, valid_pt) is None
    assert calc_shoulder_abduction(valid_pt, valid_pt, None) is None

    assert calc_trunk_lean(None, valid_pt, valid_pt, valid_pt) is None
    assert calc_shoulder_tilt(None, valid_pt) is None


def test_analyzer_with_missing_keypoints():
    analyzer = RehabKinematicsAnalyzer(min_conf=0.4)
    # Empty keypoints input
    result = analyzer.analyze([])

    # All angles must be None
    for k, v in result["angles"].items():
        assert v is None, f"Expected None for angle {k}, got {v}"

    # All compensations must be None (not False)
    for k, v in result["compensations"].items():
        assert v is None, f"Expected None for compensation {k}, got {v}"

    assert result["status"] == "UNKNOWN"
    assert result["valid_points"] == {}


# =========================================================================== #
# 3. Debounce State Machine: 3-Frame Trigger & 3-Frame Recovery
# =========================================================================== #

def test_debounce_shrug_trigger_and_recovery():
    analyzer = RehabKinematicsAnalyzer(shrug_threshold_deg=10.0, debounce_frames=3)

    # Frame 0: level shoulders (tilt = 0.0°) and upright torso -> NORMAL
    pose_normal = {
        5: [100.0, 200.0, 0.9],
        6: [300.0, 200.0, 0.9],
        11: [100.0, 400.0, 0.9],
        12: [300.0, 400.0, 0.9],
    }
    # Shrugged shoulders: tilt = atan2(50, 200) = 14.04° > 10.0°
    pose_shrug = {
        5: [100.0, 150.0, 0.9],  # left shoulder raised
        6: [300.0, 200.0, 0.9],
        11: [100.0, 400.0, 0.9],
        12: [300.0, 400.0, 0.9],
    }

    # Initial state
    assert analyzer.analyze(pose_normal)["compensations"]["shoulder_shrug"] is False

    # Frame 1 with shrug: count=1 (<3) -> still False
    r1 = analyzer.analyze(pose_shrug)
    assert r1["raw_compensations"]["shoulder_shrug"] is True
    assert r1["compensations"]["shoulder_shrug"] is False

    # Frame 2 with shrug: count=2 (<3) -> still False
    r2 = analyzer.analyze(pose_shrug)
    assert r2["compensations"]["shoulder_shrug"] is False

    # Frame 3 with shrug: count=3 (>=3) -> triggers True!
    r3 = analyzer.analyze(pose_shrug)
    assert r3["compensations"]["shoulder_shrug"] is True
    assert r3["status"] == "COMPENSATION DETECTED"

    # Frame 4 with shrug: sustained True
    r4 = analyzer.analyze(pose_shrug)
    assert r4["compensations"]["shoulder_shrug"] is True

    # Recovery Frame 1 with normal: false_count=1 (<3) -> still True (debounced)
    r5 = analyzer.analyze(pose_normal)
    assert r5["raw_compensations"]["shoulder_shrug"] is False
    assert r5["compensations"]["shoulder_shrug"] is True

    # Recovery Frame 2 with normal: false_count=2 (<3) -> still True
    r6 = analyzer.analyze(pose_normal)
    assert r6["compensations"]["shoulder_shrug"] is True

    # Recovery Frame 3 with normal: false_count=3 (>=3) -> recovered to False!
    r7 = analyzer.analyze(pose_normal)
    assert r7["compensations"]["shoulder_shrug"] is False
    assert r7["status"] == "NORMAL"


def test_debounce_trunk_lean_trigger_and_recovery():
    analyzer = RehabKinematicsAnalyzer(trunk_lean_threshold_deg=12.0, debounce_frames=3)

    # Upright pose (lean = 0.0°)
    pose_upright = {
        5: [150.0, 100.0, 0.9], 6: [250.0, 100.0, 0.9],
        11: [150.0, 300.0, 0.9], 12: [250.0, 300.0, 0.9],
    }
    # Leaning pose: shoulder center (300, 100), pelvis center (200, 300)
    # dx=-100, dy=200 => atan2(100, 200) = 26.56° > 12.0°
    pose_lean = {
        5: [250.0, 100.0, 0.9], 6: [350.0, 100.0, 0.9],
        11: [150.0, 300.0, 0.9], 12: [250.0, 300.0, 0.9],
    }

    # Frame 1: lean
    assert analyzer.analyze(pose_lean)["compensations"]["trunk_lean"] is False
    # Frame 2: lean
    assert analyzer.analyze(pose_lean)["compensations"]["trunk_lean"] is False
    # Frame 3: lean -> triggers!
    res = analyzer.analyze(pose_lean)
    assert res["compensations"]["trunk_lean"] is True
    assert res["status"] == "COMPENSATION DETECTED"

    # Recovery: 2 frames upright -> still True
    assert analyzer.analyze(pose_upright)["compensations"]["trunk_lean"] is True
    assert analyzer.analyze(pose_upright)["compensations"]["trunk_lean"] is True
    # 3rd frame upright -> recovered!
    assert analyzer.analyze(pose_upright)["compensations"]["trunk_lean"] is False


def test_debounce_interrupted_by_missing_data():
    debouncer = DebounceFilter(trigger_frames=3, recovery_frames=3)
    # 2 frames True
    assert debouncer.update(True) is False
    assert debouncer.update(True) is False
    # Frame 3 is None (sensor dropout)
    assert debouncer.update(None) is None
    # Streak must be reset: subsequent True frames must start over
    assert debouncer.update(True) is False
    assert debouncer.update(True) is False
    assert debouncer.update(True) is True  # Only now triggers after 3 consecutive frames


# =========================================================================== #
# 4. App Step, Finite Simulation, and Overlay Geometry Verification
# =========================================================================== #

def test_app_step_and_geometry():
    app = RehabPostureAnalysisApp()
    app.setup({
        "shrug_threshold_deg": 10.0,
        "trunk_lean_threshold_deg": 12.0,
        "debounce_frames": 3,
    })

    w, h = 1280, 720
    sim_pose = app.generate_simulated_pose(1, total_frames=60, w=w, h=h)
    res = app.step(sim_pose, frame_size=(w, h))

    assert "analysis" in res
    assert "geometry" in res
    assert "status" in res

    geom_builder = res["geometry"]
    items = geom_builder.build()
    assert len(items) > 10

    # Ensure primitives satisfy strict GeometryBuilder verification
    strict_rebuilder = GeometryBuilder()
    strict_rebuilder.extend(items)
    assert len(strict_rebuilder) == len(items)

    # Ensure Result Hub sanitization passes
    manifest = json.load(open(os.path.join(HERE, "manifest.json")))
    policy = manifest["render"]["geometry"]
    clean = sanitize_geometry(
        items,
        space="pixel_points",
        allowed_types=policy["types"],
        max_items=policy["max_items"],
        max_points=policy["max_points"],
        default_style=policy["style"],
        frame_size=(w, h),
    )
    assert len(clean) == len(items)
    assert all(it["space"] == "pixel_points" for it in clean)

    # Verify panel labels exist
    labels = [it["label"] for it in clean if "label" in it]
    assert any("Exercise: Shoulder Abduction" in lbl for lbl in labels)
    assert any("Status: NORMAL" in lbl for lbl in labels)


def test_app_simulation_loop():
    app = RehabPostureAnalysisApp()
    app.setup({})
    # Run 60 frames and confirm compensation was triggered and recovered during run
    results = app.run_simulation(frames=60, w=1280, h=720, verbose=False)
    assert len(results) == 60

    statuses = [r["status"] for r in results]
    assert "NORMAL" in statuses
    assert "COMPENSATION DETECTED" in statuses


# =========================================================================== #
# 5. Canonical v2 Manifest Validation
# =========================================================================== #

def test_manifest_validation():
    sys.path.insert(0, os.path.join(ROOT, "market"))
    from appmgr import manifest as contract
    data = json.load(open(os.path.join(HERE, "manifest.json")))
    assert contract.validate_manifest(data) == 2


# =========================================================================== #
# 6. Additional Regression & Hardening Tests
# =========================================================================== #

def test_import_all_kinematics():
    import kinematics
    all_symbols = kinematics.__all__
    assert "COCO_ANKLE" not in all_symbols
    assert "COCO_L_ANKLE" in all_symbols
    assert "COCO_R_ANKLE" in all_symbols
    for sym in all_symbols:
        assert hasattr(kinematics, sym), f"Symbol {sym} in __all__ not found in kinematics"


def test_numpy_array_keypoints_compatibility():
    import numpy as np
    kpts_arr = np.zeros((17, 3), dtype=np.float32)
    kpts_arr[0] = [100.0, 50.0, 0.95]    # nose
    kpts_arr[5] = [80.0, 100.0, 0.95]    # l_shoulder
    kpts_arr[6] = [120.0, 100.0, 0.95]   # r_shoulder
    kpts_arr[7] = [60.0, 150.0, 0.95]    # l_elbow
    kpts_arr[9] = [60.0, 200.0, 0.95]    # l_wrist
    kpts_arr[11] = [85.0, 250.0, 0.95]   # l_hip
    kpts_arr[12] = [115.0, 250.0, 0.95]  # r_hip
    kpts_arr[13] = [85.0, 350.0, 0.95]   # l_knee
    kpts_arr[15] = [85.0, 450.0, 0.95]   # l_ankle

    pt5 = extract_point(kpts_arr, 5, min_conf=0.4)
    assert pt5 is not None
    assert pytest.approx(80.0, abs=1e-3) == pt5[0]
    assert pytest.approx(100.0, abs=1e-3) == pt5[1]

    analyzer = RehabKinematicsAnalyzer(min_conf=0.4)
    res = analyzer.analyze(kpts_arr)
    assert res["angles"]["left_elbow_flexion_deg"] is not None
    assert res["angles"]["left_shoulder_abduction_deg"] is not None
    assert res["status"] in ("NORMAL", "COMPENSATION DETECTED")

    res_dict = analyzer.analyze({"keypoints": kpts_arr})
    assert res_dict["angles"]["left_elbow_flexion_deg"] == res["angles"]["left_elbow_flexion_deg"]


def test_renderer_non_positive_frame_size():
    from renderer import RehabGeometryRenderer
    renderer = RehabGeometryRenderer()
    dummy_analysis = {
        "valid_points": {0: (100.0, 100.0), 5: (80.0, 120.0), 6: (120.0, 120.0)},
        "compensations": {"shoulder_shrug": False, "trunk_lean": False},
        "angles": {},
        "status": "NORMAL",
    }
    for invalid_size in [(0, 720), (1280, 0), (0, 0), (-1280, 720), (1280, -720), (-1, -1)]:
        geom = renderer.render(dummy_analysis, frame_size=invalid_size)
        assert len(geom) == 0


def test_renderer_out_of_bounds_filtering():
    from renderer import RehabGeometryRenderer
    renderer = RehabGeometryRenderer()
    analysis = {
        "valid_points": {
            0: (100.0, 100.0),
            1: (-50.0, 100.0),   # x < 0
            2: (1500.0, 100.0),  # x > w
            3: (100.0, -20.0),   # y < 0
            4: (100.0, 900.0),   # y > h
        },
        "compensations": {},
        "angles": {},
        "status": "NORMAL",
    }
    geom = renderer.render(analysis, frame_size=(1280, 720))
    primitives = geom.build()
    limb_ids = [p["id"] for p in primitives if p["id"].startswith("limb-")]
    assert len(limb_ids) == 0
    kpt_ids = [p["id"] for p in primitives if p["id"].startswith("kpt-")]
    assert kpt_ids == ["kpt-0"]


def test_renderer_long_exercise_name_truncation():
    from renderer import RehabGeometryRenderer
    renderer = RehabGeometryRenderer()
    long_name = "A" * 200
    geom = renderer.render({"valid_points": {}, "compensations": {}, "angles": {}, "status": "NORMAL"},
                           frame_size=(1280, 720), exercise_name=long_name)
    primitives = geom.build()
    ex_label = [p["label"] for p in primitives if p.get("id") == "panel-line-0"][0]
    assert len(ex_label) <= 128
    assert ex_label.endswith("...")


def test_on_params_changed_hot_reload():
    app = RehabPostureAnalysisApp()
    app.setup({
        "shrug_threshold_deg": 10.0,
        "trunk_lean_threshold_deg": 12.0,
        "debounce_frames": 3,
        "min_conf": 0.4,
    })
    assert app.analyzer.shrug_threshold_deg == 10.0
    assert app.analyzer.trunk_lean_threshold_deg == 12.0
    assert app.analyzer.debounce_frames == 3
    assert app.analyzer.min_conf == 0.4

    app.on_params_changed({
        "shrug_threshold_deg": 25.0,
        "trunk_lean_threshold_deg": 18.0,
        "debounce_frames": 5,
        "min_conf": 0.75,
    })
    assert app.shrug_threshold_deg == 25.0
    assert app.trunk_lean_threshold_deg == 18.0
    assert app.debounce_frames == 5
    assert app.min_conf == 0.75
    assert app.analyzer.shrug_threshold_deg == 25.0
    assert app.analyzer.trunk_lean_threshold_deg == 18.0
    assert app.analyzer.debounce_frames == 5
    assert app.analyzer.min_conf == 0.75
    assert app.analyzer.shrug_debouncer.trigger_frames == 5

    app.shrug_threshold_deg = 15.0
    app.on_params_changed({"shrug_threshold_deg"})
    assert app.analyzer.shrug_threshold_deg == 15.0


def test_simulation_multi_cycle_no_negative_abduction():
    app = RehabPostureAnalysisApp()
    app.setup({})
    for frame_no in range(0, 301):
        pts = app.generate_simulated_pose(frame_no, total_frames=60, w=1280, h=720)
        res = app.step(pts, frame_size=(1280, 720))
        abd = res["angles"]["left_shoulder_abduction_deg"]
        assert abd is not None
        assert abd >= -1e-6, f"Frame {frame_no} produced negative abduction: {abd}"
        assert abd <= 180.0, f"Frame {frame_no} produced invalid abduction: {abd}"


def test_rendered_primitives_within_manifest_limits():
    app = RehabPostureAnalysisApp()
    app.setup({})
    manifest = json.load(open(os.path.join(HERE, "manifest.json")))
    max_items = manifest["render"]["geometry"]["max_items"]
    max_points = manifest["render"]["geometry"]["max_points"]

    for f in range(1, 61):
        pose = app.generate_simulated_pose(f, total_frames=60)
        res = app.step(pose, frame_size=(1280, 720))
        items = res["geometry"].build()
        assert len(items) <= max_items, f"Frame {f} exceeded max_items ({len(items)} > {max_items})"
        total_pts = sum(len(it.get("points", [])) for it in items)
        assert total_pts <= max_points, f"Frame {f} exceeded max_points ({total_pts} > {max_points})"


def test_lying_inverted_and_unknown_status_protection():
    l_sh = (150.0, 300.0)
    r_sh = (250.0, 300.0)
    l_hip = (150.0, 100.0)
    r_hip = (250.0, 100.0)
    assert calc_trunk_lean(l_sh, r_sh, l_hip, r_hip) is None

    analyzer = RehabKinematicsAnalyzer()
    res = analyzer.analyze({
        5: [100.0, 200.0, 0.9],
        6: [300.0, 200.0, 0.9],
    })
    assert res["compensations"]["shoulder_shrug"] is False
    assert res["compensations"]["trunk_lean"] is None
    assert res["status"] == "UNKNOWN"

    analyzer_clamped = RehabKinematicsAnalyzer(
        shrug_threshold_deg=float("nan"),
        trunk_lean_threshold_deg=-50.0,
        debounce_frames=0,
        min_conf=5.0,
    )
    assert math.isfinite(analyzer_clamped.shrug_threshold_deg)
    assert analyzer_clamped.trunk_lean_threshold_deg >= 1.0
    assert analyzer_clamped.debounce_frames >= 1
    assert analyzer_clamped.min_conf <= 1.0


# =========================================================================== #
# 6. Production Extension Tests: 33-point Topology, App Switching & HUD
# =========================================================================== #

def test_renderer_extended_hud_elements():
    """Verify that renderer HUD dashboard includes Reps, Phase, ROM and warnings on INVALID."""
    from renderer import RehabGeometryRenderer

    renderer = RehabGeometryRenderer()

    # Normal valid exercise result
    dummy_analysis = {
        "valid_points": {0: (100, 100), 5: (100, 200), 6: (200, 200), 11: (100, 300), 12: (200, 300)},
        "compensations": {"shoulder_shrug": False, "trunk_lean": False},
        "angles": {},
        "status": "NORMAL",
        "exercise_result": {
            "reps": 3,
            "phase": "ascent",
            "current_rom_deg": 125.4,
            "peak_rom_deg": 88.0,
            "score": 92.0,
            "valid": True,
            "status": "NORMAL",
            "compensations": {},
        }
    }
    geom = renderer.render(dummy_analysis, frame_size=(1280, 720), exercise_name="squat")
    items = geom.build()
    labels = [p["label"] for p in items if "label" in p]

    assert any("Exercise: Squat" in l for l in labels)
    assert any("Phase: ASCENT | Reps: 3" in l for l in labels)
    assert any("ROM: 125.4° (Peak: 88.0°)" in l for l in labels)
    assert any("Score: 92" in l for l in labels)
    assert any("Status: NORMAL" in l for l in labels)

    # Occluded / Invalid exercise result
    invalid_analysis = {
        "valid_points": {},
        "compensations": {},
        "angles": {},
        "status": "INVALID",
        "exercise_result": {
            "reps": 0,
            "phase": "standing",
            "current_rom_deg": None,
            "peak_rom_deg": None,
            "score": None,
            "valid": False,
            "status": "INVALID",
            "compensations": {},
        }
    }
    geom_invalid = renderer.render(invalid_analysis, frame_size=(1280, 720), exercise_name="squat")
    items_invalid = geom_invalid.build()
    labels_invalid = [p["label"] for p in items_invalid if "label" in p]

    assert any("[!] OCCLUDED / INVALID" in l for l in labels_invalid)
    assert any("Score: -- (INVALID)" in l for l in labels_invalid)


def test_app_step_with_33_blazepose_and_exercise_switching():
    """Verify that App step handles standard 33-point BlazePose and supports exercise switching."""
    app = RehabPostureAnalysisApp()
    app.setup({"exercise": "shoulder_abduction"})

    assert app.exercise == "shoulder_abduction"
    assert app.tracker.exercise_name == "shoulder_abduction"

    pose33 = app.generate_simulated_pose(10, total_frames=60, w=1280, h=720)
    assert len(pose33) == 33, f"Expected 33 keypoints, got {len(pose33)}"

    res = app.step(pose33, frame_size=(1280, 720))
    assert res["valid"] is True
    assert res["exercise_result"].exercise_name == "shoulder_abduction"
    assert "reps" in res
    assert "phase" in res
    assert "score" in res

    # Hot reload exercise to squat
    app.on_params_changed({"exercise": "squat"})
    assert app.exercise == "squat"
    assert app.tracker.exercise_name == "squat"

    res_squat = app.step(pose33, frame_size=(1280, 720))
    assert res_squat["exercise_result"].exercise_name == "squat"
    assert res_squat["valid"] is True


def test_dual_platform_manifest_declarations():
    """Verify manifest declares needs_model=True and models for RV1126B (.rknn) and SG2002 (.cvimodel)."""
    manifest_path = os.path.join(HERE, "manifest.json")
    with open(manifest_path, "r", encoding="utf-8") as f:
        data = json.load(f)

    assert data.get("needs_model") is True
    models = data.get("models", [])
    assert len(models) >= 1
    m0 = models[0]
    assert m0.get("keypoints") == "blazepose33"
    assert m0.get("file", "").endswith(".rknn")
    assert m0.get("file_sg2002", "").endswith(".cvimodel")


def test_on_params_changed_synchronizes_tracker():
    """Requirement 3 & 6: Verify app.on_params_changed() synchronizes debounce_frames, min_conf,
    and thresholds to app.tracker, and updates internal DebounceFilter window_size."""
    app = RehabPostureAnalysisApp()
    app.setup({"exercise": "shoulder_abduction"})

    app.on_params_changed({
        "debounce_frames": 4,
        "min_conf": 0.65,
        "shrug_threshold_deg": 18.0,
        "trunk_lean_threshold_deg": 22.0,
    })

    assert app.tracker.debounce_frames == 4
    assert app.tracker.min_conf == 0.65
    assert app.tracker.shrug_threshold_deg == 18.0
    assert app.tracker.trunk_lean_threshold_deg == 22.0

    # Ensure internal filters updated window_size / trigger_frames
    assert app.tracker.shrug_filter.window_size == 4
    assert app.tracker.shrug_filter.trigger_frames == 4
    assert app.tracker.trunk_filter.window_size == 4
    assert app.tracker.stage_filter.window_size == 4

    # Test hot reloading squat tracker thresholds
    app.on_params_changed({"exercise": "squat", "valgus_threshold_deg": 14.0})
    assert app.tracker.exercise_name == "squat"
    assert app.tracker.debounce_frames == 4
    assert app.tracker.valgus_threshold_deg == 14.0
    assert app.tracker.valgus_filter.window_size == 4


def test_app_step_invalid_pose_produces_invalid_status():
    """Requirement 2 & 6: Verify app.step() with invalid keypoints strictly yields top-level
    status == 'INVALID' (never masked as 'NORMAL' or analyzer fallback)."""
    app = RehabPostureAnalysisApp()
    app.setup({"exercise": "shoulder_abduction"})

    # 1. Empty dict
    res_empty = app.step({})
    assert res_empty["status"] == "INVALID"
    assert res_empty["valid"] is False
    assert res_empty["score"] is None
    assert res_empty["exercise_result"].status == "INVALID"

    # 2. None input
    res_none = app.step(None)
    assert res_none["status"] == "INVALID"
    assert res_none["valid"] is False
    assert res_none["score"] is None
    assert res_none["exercise_result"].status == "INVALID"

    # 3. Non-standard length sequence (e.g. 5 points)
    res_seq5 = app.step([[0.0, 0.0, 0.0] for _ in range(5)])
    assert res_seq5["status"] == "INVALID"
    assert res_seq5["valid"] is False
    assert res_seq5["score"] is None
    assert res_seq5["exercise_result"].status == "INVALID"


def test_renderer_hud_17_point_squat_missing_heels_displays_unknown_incomplete():
    """Verify that when 17-point COCO squat is evaluated (missing heel/toe keypoints):
    1. exercise_result.compensations['heel_lift'] is None.
    2. renderer HUD dashboard displays 'Comps: UNKNOWN / INCOMPLETE' and NEVER 'NONE (NORMAL)'.
    3. Both standalone renderer.render() and app.step() prioritize exercise_result.compensations."""
    from exercises import SquatRehabTracker
    from renderer import RehabGeometryRenderer

    # 17-point COCO pose without heels or foot index
    kpts17 = {
        0: (300.0, 100.0, 1.0),
        5: (350.0, 180.0, 1.0),   # l_shoulder
        6: (250.0, 180.0, 1.0),   # r_shoulder
        11: (340.0, 340.0, 1.0),  # l_hip
        12: (260.0, 340.0, 1.0),  # r_hip
        13: (340.0, 470.0, 1.0),  # l_knee
        14: (260.0, 470.0, 1.0),  # r_knee
        15: (340.0, 600.0, 1.0),  # l_ankle
        16: (260.0, 600.0, 1.0),  # r_ankle
    }

    # Evaluate with tracker
    tracker = SquatRehabTracker(debounce_frames=1)
    res = tracker.update(kpts17)
    assert res.valid is True
    assert res.compensations["heel_lift"] is None
    assert res.status == "UNKNOWN"
    assert res.score is None

    # Test standalone renderer.render() with exercise_result passed
    renderer = RehabGeometryRenderer()
    dummy_analysis = {
        "valid_points": {k: (v[0], v[1]) for k, v in kpts17.items()},
        "compensations": {"shoulder_shrug": False, "trunk_lean": False},  # old kinematics
        "angles": {},
        "status": "NORMAL",
        "exercise_result": res,
    }
    geom = renderer.render(dummy_analysis, frame_size=(1280, 720), exercise_name="squat", exercise_result=res)
    items = geom.build()
    labels = [p["label"] for p in items if "label" in p]
    comp_labels = [l for l in labels if l.startswith("Comps:")]

    assert len(comp_labels) == 1
    assert "UNKNOWN" in comp_labels[0] or "INCOMPLETE" in comp_labels[0]
    assert "NONE (NORMAL)" not in comp_labels[0]

    # Test integrated via app.step()
    app = RehabPostureAnalysisApp()
    app.setup({"exercise": "squat"})
    step_out = app.step(kpts17)
    assert step_out["status"] == "UNKNOWN"
    assert step_out["score"] is None
    assert step_out["compensations"]["heel_lift"] is None

    app_geom = step_out["geometry"]
    app_items = app_geom.build()
    app_labels = [p["label"] for p in app_items if "label" in p]
    app_comp_labels = [l for l in app_labels if l.startswith("Comps:")]

    assert len(app_comp_labels) == 1
    assert "UNKNOWN" in app_comp_labels[0] or "INCOMPLETE" in app_comp_labels[0]
    assert "NONE (NORMAL)" not in app_comp_labels[0]

