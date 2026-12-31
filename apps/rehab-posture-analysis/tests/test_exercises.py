"""Comprehensive unit test suite for modular rehabilitation exercise trackers."""
from __future__ import annotations

import math
import os
import sys
import pytest

BASE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
# The app is in the parent directory, or in its rehab/ subdirectory.
HERE = BASE if os.path.exists(os.path.join(BASE, "app.py")) else os.path.join(BASE, "rehab")
if HERE not in sys.path:
    sys.path.insert(0, HERE)

from exercises import (
    BaseExerciseTracker,
    BicepCurlTracker,
    ExerciseResult,
    SeatedKneeExtensionTracker,
    ShoulderAbductionTracker,
    SquatRehabTracker,
    get_exercise_tracker,
    list_exercises,
)
from kinematics import (
    COCO_L_ANKLE,
    COCO_L_ELBOW,
    COCO_L_HIP,
    COCO_L_KNEE,
    COCO_L_SHOULDER,
    COCO_L_WRIST,
    COCO_R_ANKLE,
    COCO_R_ELBOW,
    COCO_R_HIP,
    COCO_R_KNEE,
    COCO_R_SHOULDER,
    COCO_R_WRIST,
    calc_knee_valgus,
)


# =========================================================================== #
# Helper Fixtures to Generate Synthetic Keypoints
# =========================================================================== #

def make_base_skeleton() -> dict[int, tuple[float, float, float]]:
    """Generate a standard frontal standing skeleton in COCO-17 format (conf=1.0)."""
    return {
        0: (300.0, 100.0, 1.0),   # nose
        1: (290.0, 90.0, 1.0),    # l_eye
        2: (310.0, 90.0, 1.0),    # r_eye
        3: (280.0, 95.0, 1.0),    # l_ear
        4: (320.0, 95.0, 1.0),    # r_ear
        COCO_L_SHOULDER: (350.0, 180.0, 1.0),
        COCO_R_SHOULDER: (250.0, 180.0, 1.0),
        COCO_L_ELBOW: (350.0, 280.0, 1.0),
        COCO_R_ELBOW: (250.0, 280.0, 1.0),
        COCO_L_WRIST: (350.0, 380.0, 1.0),
        COCO_R_WRIST: (250.0, 380.0, 1.0),
        COCO_L_HIP: (340.0, 340.0, 1.0),
        COCO_R_HIP: (260.0, 340.0, 1.0),
        COCO_L_KNEE: (340.0, 470.0, 1.0),
        COCO_R_KNEE: (260.0, 470.0, 1.0),
        COCO_L_ANKLE: (340.0, 600.0, 1.0),
        COCO_R_ANKLE: (260.0, 600.0, 1.0),
    }


def make_squat_frame(knee_angle_deg: float,
                     valgus: bool = False,
                     trunk_lean_deg: float = 0.0,
                     heel_lift: bool = False,
                     asymmetric: bool = False) -> dict[int, tuple[float, float, float]]:
    """Synthesize a frame for squat tracking with specified knee angle and compensations."""
    kpts = make_base_skeleton()

    # Knee and ankle positions
    l_ank = (340.0, 600.0, 1.0)
    r_ank = (260.0, 600.0, 1.0)
    kpts[COCO_L_ANKLE] = l_ank
    kpts[COCO_R_ANKLE] = r_ank

    th = math.radians(knee_angle_deg)
    tan_half = math.tan(th / 2.0)
    dx = 130.0 / max(1e-4, tan_half)

    if valgus:
        # Inward knee collapse towards center
        l_knee_x = 340.0 - 40.0
        r_knee_x = 260.0 + 40.0
    else:
        # Outward knee tracking
        l_knee_x = 340.0 + dx
        r_knee_x = 260.0 - dx

    kpts[COCO_L_KNEE] = (l_knee_x, 470.0, 1.0)
    kpts[COCO_R_KNEE] = (r_knee_x, 470.0, 1.0)
    kpts[COCO_L_HIP] = (340.0, 340.0, 1.0)

    if asymmetric:
        # Right knee has different angle (25° difference)
        r_th = math.radians(max(30.0, knee_angle_deg - 25.0))
        r_tan_half = math.tan(r_th / 2.0)
        r_dx = 130.0 / max(1e-4, r_tan_half)
        kpts[COCO_R_KNEE] = (260.0 - r_dx, 470.0, 1.0)
        kpts[COCO_R_HIP] = (260.0, 340.0, 1.0)
    else:
        kpts[COCO_R_HIP] = (260.0, 340.0, 1.0)

    # Trunk Lean: tilt shoulders relative to hips
    hip_mid_x = 300.0
    hip_mid_y = 340.0
    torso_len = 160.0
    lean_rad = math.radians(trunk_lean_deg)
    sh_mid_x = hip_mid_x - torso_len * math.sin(lean_rad)
    sh_mid_y = hip_mid_y - torso_len * math.cos(lean_rad)

    kpts[COCO_L_SHOULDER] = (sh_mid_x + 50.0, sh_mid_y, 1.0)
    kpts[COCO_R_SHOULDER] = (sh_mid_x - 50.0, sh_mid_y, 1.0)

    # Heel lift (BlazePose 33 format keypoints 27..32)
    if heel_lift:
        kpts[27] = (340.0, 590.0, 1.0)
        kpts[28] = (260.0, 590.0, 1.0)
        kpts[29] = (340.0, 570.0, 1.0)
        kpts[30] = (260.0, 570.0, 1.0)
        kpts[31] = (340.0, 600.0, 1.0)
        kpts[32] = (260.0, 600.0, 1.0)
    else:
        kpts[27] = (340.0, 600.0, 1.0)
        kpts[28] = (260.0, 600.0, 1.0)
        kpts[29] = (340.0, 600.0, 1.0)
        kpts[30] = (260.0, 600.0, 1.0)
        kpts[31] = (340.0, 600.0, 1.0)
        kpts[32] = (260.0, 600.0, 1.0)

    return kpts


def make_shoulder_frame(abduction_deg: float,
                        shrug: bool = False,
                        lateral_lean_deg: float = 0.0) -> dict[int, tuple[float, float, float]]:
    """Synthesize a frame for shoulder abduction with specified angle and compensations."""
    kpts = make_base_skeleton()

    # Shoulders
    l_sh_y = 180.0
    r_sh_y = 180.0
    if shrug:
        # Left shoulder shrugged up (smaller y in image)
        l_sh_y = 150.0  # Tilt angle arctan(30/100) ~ 16.7° > 10.0°

    l_sh = (350.0, l_sh_y, 1.0)
    r_sh = (250.0, r_sh_y, 1.0)
    kpts[COCO_L_SHOULDER] = l_sh
    kpts[COCO_R_SHOULDER] = r_sh

    # Hips
    l_hip = (350.0, 340.0, 1.0)
    r_hip = (250.0, 340.0, 1.0)
    if lateral_lean_deg > 0.0:
        # Tilt torso line
        rad = math.radians(lateral_lean_deg)
        l_hip = (350.0 + 160.0 * math.sin(rad), 180.0 + 160.0 * math.cos(rad), 1.0)
        r_hip = (250.0 + 160.0 * math.sin(rad), 180.0 + 160.0 * math.cos(rad), 1.0)
    kpts[COCO_L_HIP] = l_hip
    kpts[COCO_R_HIP] = r_hip

    # Left arm abduction angle relative to downward torso vector
    # Shoulder=(350, l_sh_y), arm_len=120
    abd_rad = math.radians(abduction_deg)
    l_el_x = l_sh[0] + 120.0 * math.sin(abd_rad)
    l_el_y = l_sh[1] + 120.0 * math.cos(abd_rad)
    kpts[COCO_L_ELBOW] = (l_el_x, l_el_y, 1.0)
    kpts[COCO_L_WRIST] = (l_el_x + 100.0 * math.sin(abd_rad), l_el_y + 100.0 * math.cos(abd_rad), 1.0)

    # Right arm hanging down
    kpts[COCO_R_ELBOW] = (250.0, 280.0, 1.0)
    kpts[COCO_R_WRIST] = (250.0, 380.0, 1.0)

    return kpts


def make_curl_frame(elbow_flexion_deg: float,
                    backward_lean_deg: float = 0.0,
                    elbow_flare: bool = False) -> dict[int, tuple[float, float, float]]:
    """Synthesize a frame for bicep curl tracking with specified elbow flexion angle."""
    kpts = make_base_skeleton()

    # Torso
    lean_rad = math.radians(backward_lean_deg)
    l_sh_x = 350.0 - 160.0 * math.sin(lean_rad)
    l_sh_y = 340.0 - 160.0 * math.cos(lean_rad)
    r_sh_x = 250.0 - 160.0 * math.sin(lean_rad)
    r_sh_y = 340.0 - 160.0 * math.cos(lean_rad)

    kpts[COCO_L_SHOULDER] = (l_sh_x, l_sh_y, 1.0)
    kpts[COCO_R_SHOULDER] = (r_sh_x, r_sh_y, 1.0)
    kpts[COCO_L_HIP] = (350.0, 340.0, 1.0)
    kpts[COCO_R_HIP] = (250.0, 340.0, 1.0)

    # Elbow
    l_el_x = l_sh_x
    l_el_y = l_sh_y + 120.0
    if elbow_flare:
        # Elbow drifts outward laterally
        l_el_x = l_sh_x + 70.0  # 70/120 = 0.58 > 0.45 flare ratio threshold
    kpts[COCO_L_ELBOW] = (l_el_x, l_el_y, 1.0)

    # Wrist: vertex is elbow. Shoulder -> Elbow is pointing down.
    # Angle elbow_flexion_deg between BA (Elbow->Shoulder) and BC (Elbow->Wrist).
    # BA is roughly (0, -120).
    # When flexion=180°: BC points down (0, 100).
    # When flexion=90°: BC points forward/right (100, 0).
    # When flexion=40°: BC points up and right.
    flex_rad = math.radians(180.0 - elbow_flexion_deg)
    l_wr_x = l_el_x + 100.0 * math.sin(flex_rad)
    l_wr_y = l_el_y + 100.0 * math.cos(flex_rad)
    kpts[COCO_L_WRIST] = (l_wr_x, l_wr_y, 1.0)

    return kpts


def make_knee_ext_frame(knee_angle_deg: float,
                        trunk_recline_deg: float = 0.0) -> dict[int, tuple[float, float, float]]:
    """Synthesize a frame for seated knee extension."""
    kpts = make_base_skeleton()

    # Torso
    lean_rad = math.radians(trunk_recline_deg)
    l_sh_x = 350.0 - 160.0 * math.sin(lean_rad)
    l_sh_y = 340.0 - 160.0 * math.cos(lean_rad)
    r_sh_x = 250.0 - 160.0 * math.sin(lean_rad)
    r_sh_y = 340.0 - 160.0 * math.cos(lean_rad)

    kpts[COCO_L_SHOULDER] = (l_sh_x, l_sh_y, 1.0)
    kpts[COCO_R_SHOULDER] = (r_sh_x, r_sh_y, 1.0)
    kpts[COCO_L_HIP] = (350.0, 340.0, 1.0)
    kpts[COCO_R_HIP] = (250.0, 340.0, 1.0)

    # Hip at (350, 340), seated thigh horizontal forward to knee (350, 450)
    l_knee = (350.0, 450.0)
    r_knee = (250.0, 450.0)
    kpts[COCO_L_KNEE] = (l_knee[0], l_knee[1], 1.0)
    kpts[COCO_R_KNEE] = (r_knee[0], r_knee[1], 1.0)

    # Ankle: vertex at knee. Angle between Hip-Knee-Ankle is knee_angle_deg
    # Knee -> Hip is (0, -110)
    # Ankle is at angle knee_angle_deg from Knee->Hip
    ang_rad = math.radians(180.0 - knee_angle_deg)
    l_ank_x = l_knee[0] + 110.0 * math.sin(ang_rad)
    l_ank_y = l_knee[1] + 110.0 * math.cos(ang_rad)
    r_ank_x = r_knee[0] + 110.0 * math.sin(ang_rad)
    r_ank_y = r_knee[1] + 110.0 * math.cos(ang_rad)
    kpts[COCO_L_ANKLE] = (l_ank_x, l_ank_y, 1.0)
    kpts[COCO_R_ANKLE] = (r_ank_x, r_ank_y, 1.0)

    return kpts


# =========================================================================== #
# Test Cases
# =========================================================================== #

def test_exercise_registry():
    """Verify registry listing and factory lookup for all exercises."""
    exercises = list_exercises()
    assert "squat" in exercises
    assert "shoulder_abduction" in exercises
    assert "bicep_curl" in exercises
    assert "seated_knee_extension" in exercises

    tracker = get_exercise_tracker("squat")
    assert isinstance(tracker, SquatRehabTracker)

    tracker = get_exercise_tracker("shoulder_abduction")
    assert isinstance(tracker, ShoulderAbductionTracker)

    tracker = get_exercise_tracker("bicep_curl")
    assert isinstance(tracker, BicepCurlTracker)

    tracker = get_exercise_tracker("seated_knee_extension")
    assert isinstance(tracker, SeatedKneeExtensionTracker)

    with pytest.raises(ValueError):
        get_exercise_tracker("unsupported_exercise_name")


def test_squat_three_ideal_repetitions():
    """3 repetitions of Squat -> count = 3 and the expected stage transitions."""
    tracker = SquatRehabTracker(debounce_frames=1)
    assert tracker.count == 0
    assert tracker.stage == "standing"

    # Angles profile per rep: standing(175°) -> descent(130°) -> bottom(90°) -> ascent(130°) -> standing(170°)
    rep_profile = [
        (175.0, "standing"),
        (130.0, "descent"),
        (90.0, "bottom"),
        (130.0, "ascent"),
        (170.0, "standing"),
    ]

    for rep in range(1, 4):
        for angle, expected_stage in rep_profile:
            frame = make_squat_frame(angle, valgus=False, trunk_lean_deg=5.0)
            res = tracker.update(frame)
            assert res.stage == expected_stage

        assert tracker.count == rep
        assert res.count == rep

    assert tracker.count == 3
    assert tracker.rom_achieved >= 70.0


def test_squat_counts_reps_without_judging_form():
    """Inward knees, forward lean, raised heels and uneven legs: counted, never reported."""
    tracker = SquatRehabTracker(debounce_frames=1)
    for angle in (175.0, 130.0, 90.0, 130.0, 170.0):
        res = tracker.update(make_squat_frame(angle, valgus=angle == 130.0, trunk_lean_deg=60.0,
                                              heel_lift=True, asymmetric=angle == 90.0))
        assert res.status == "COUNTING"
        assert res.compensations == {} and res.active_compensations == [] and res.score is None
    assert res.reps == 1


def test_shoulder_abduction_two_ideal_repetitions():
    """Requirement (c): 2 ideal repetitions of Shoulder Abduction -> count = 2."""
    tracker = ShoulderAbductionTracker(debounce_frames=1)
    assert tracker.count == 0
    assert tracker.stage == "rest"

    # Profile: rest(15°) -> abducting(90°) -> peak_hold(160°) -> lowering(80°) -> rest(25°)
    rep_profile = [
        (15.0, "rest"),
        (90.0, "abducting"),
        (160.0, "peak_hold"),
        (80.0, "lowering"),
        (25.0, "rest"),
    ]

    for rep in range(1, 3):
        for angle, expected_stage in rep_profile:
            frame = make_shoulder_frame(angle, shrug=False)
            res = tracker.update(frame)
            assert res.stage == expected_stage
            assert res.form_score >= 90.0
            assert len(res.active_compensations) == 0

        assert tracker.count == rep
        assert res.count == rep

    assert tracker.count == 2
    assert tracker.rom_achieved >= 130.0


def test_shoulder_abduction_145_counts_at_default_target():
    """Default rep target is 140°: a 145° abduction reaches peak_hold and counts a rep."""
    tracker = ShoulderAbductionTracker(debounce_frames=1)
    assert tracker.peak_threshold_deg == 140.0
    for angle in (15.0, 90.0, 145.0, 80.0, 25.0):
        res = tracker.update(make_shoulder_frame(angle))
    assert tracker.count == 1
    assert res.metrics["peak_threshold_deg"] == 140.0

    strict = ShoulderAbductionTracker(debounce_frames=1, peak_threshold_deg=150.0)
    for angle in (15.0, 90.0, 145.0, 80.0, 25.0):
        strict.update(make_shoulder_frame(angle))
    assert strict.count == 0


def test_shoulder_abduction_shrug_compensation():
    """Requirement (d): Shoulder Abduction with shoulder shrug -> active_compensations has 'shoulder_shrug'."""
    tracker = ShoulderAbductionTracker(debounce_frames=1)

    # Abduct with shoulder shrug
    shrug_frame = make_shoulder_frame(90.0, shrug=True)
    res = tracker.update(shrug_frame)

    assert "shoulder_shrug" in res.active_compensations
    assert res.form_score <= 85.0
    assert "耸肩" in res.feedback or "shrug" in res.feedback.lower()


def test_shoulder_abduction_lateral_lean():
    """Verify shoulder abduction detects lateral trunk lean (>12°)."""
    tracker = ShoulderAbductionTracker(debounce_frames=1)
    lean_frame = make_shoulder_frame(100.0, lateral_lean_deg=18.0)
    res = tracker.update(lean_frame)

    assert "lateral_trunk_lean" in res.active_compensations


def test_bicep_curl_ideal_vs_swinging():
    """Requirement (e): Bicep curl ideal rep vs swinging rep."""
    tracker = BicepCurlTracker(debounce_frames=1)

    # 1. Ideal repetition
    ideal_profile = [
        (170.0, "extended"),
        (110.0, "flexing"),
        (55.0, "peak"),
        (100.0, "extending"),
        (165.0, "extended"),
    ]

    for angle, expected_stage in ideal_profile:
        frame = make_curl_frame(angle, backward_lean_deg=0.0)
        res = tracker.update(frame)
        assert res.stage == expected_stage
        assert res.form_score >= 90.0
        assert len(res.active_compensations) == 0

    assert tracker.count == 1

    # 2. Swinging repetition (backward trunk lean > 15°)
    swinging_frame = make_curl_frame(100.0, backward_lean_deg=22.0)
    res_swing = tracker.update(swinging_frame)
    assert "backward_trunk_lean" in res_swing.active_compensations
    assert res_swing.form_score <= 85.0
    assert "后仰" in res_swing.feedback or "lean" in res_swing.feedback.lower()

    # 3. Flare repetition (elbow flaring outward)
    flare_frame = make_curl_frame(90.0, elbow_flare=True)
    res_flare = tracker.update(flare_frame)
    assert "elbow_flare" in res_flare.active_compensations


def test_elbow_flare_uses_the_real_arm_length_and_only_during_a_curl():
    """An upper arm pointing at the camera looks short; that alone is not a flare."""
    def pose(dx, dy, bent=True):
        elbow = (300.0 + dx, 200.0 + dy, 1.0)
        return {COCO_L_SHOULDER: (300.0, 200.0, 1.0), COCO_R_SHOULDER: (240.0, 200.0, 1.0),
                COCO_L_HIP: (295.0, 400.0, 1.0), COCO_R_HIP: (245.0, 400.0, 1.0), COCO_L_ELBOW: elbow,
                COCO_L_WRIST: (elbow[0], elbow[1] - 80, 1.0) if bent else (300.0 + 2 * dx, 200.0 + 2 * dy, 1.0)}

    def flare(*args, **kwargs):
        return BicepCurlTracker(debounce_frames=1).update(pose(*args, **kwargs)).compensations["elbow_flare"]

    assert flare(30, 40) is False      # 37 degrees in the image, but only 16 for an arm of 106 px
    assert flare(65, 80) is True
    assert flare(65, 80, bent=False) is False


def test_seated_knee_extension_ideal_vs_incomplete():
    """Requirement (f): Seated knee extension ideal rep vs incomplete rep."""
    tracker = SeatedKneeExtensionTracker(debounce_frames=1)

    # 1. Ideal rep reaching 165° (> 160° peak_hold)
    ideal_profile = [
        (90.0, "seated_90"),
        (125.0, "extending"),
        (165.0, "peak_hold"),
        (130.0, "lowering"),
        (95.0, "seated_90"),
    ]

    for angle, expected_stage in ideal_profile:
        frame = make_knee_ext_frame(angle, trunk_recline_deg=0.0)
        res = tracker.update(frame)
        assert res.stage == expected_stage
        assert res.form_score >= 90.0
        assert len(res.active_compensations) == 0

    assert tracker.count == 1
    assert tracker.rom_achieved >= 65.0

    # 2. Incomplete rep (stops at 130°, lowering without reaching 150°)
    tracker.update(make_knee_ext_frame(90.0))
    tracker.update(make_knee_ext_frame(130.0))  # extending
    # user reverses leg down to 115°
    res_incomplete = tracker.update(make_knee_ext_frame(115.0))
    assert res_incomplete.stage == "lowering"
    assert "incomplete_extension" in res_incomplete.active_compensations
    assert res_incomplete.form_score <= 80.0
    assert "伸直" in res_incomplete.feedback or "extend" in res_incomplete.feedback.lower()


def test_resting_leg_and_sitting_down_do_not_add_knee_extensions():
    def frame(left, right, drop=0.0, far_conf=1.0):
        points = {COCO_L_SHOULDER: (340.0, 150.0 + drop, 1.0), COCO_R_SHOULDER: (300.0, 150.0 + drop, far_conf)}
        for angle, hip, knee, ankle, x, conf in (
                (left, COCO_L_HIP, COCO_L_KNEE, COCO_L_ANKLE, 340.0, 1.0),
                (right, COCO_R_HIP, COCO_R_KNEE, COCO_R_ANKLE, 300.0, far_conf)):
            a = math.radians(angle)
            points[hip] = (x, 300.0 + drop, conf)
            points[knee] = (x + 100.0, 300.0 + drop, conf)
            points[ankle] = (x + 100.0 - 100.0 * math.cos(a), 300.0 + drop + 100.0 * math.sin(a), conf)
        return points

    def reps(frames):
        tracker = SeatedKneeExtensionTracker(debounce_frames=3)
        return [tracker.update(f) for f in frames][-1].reps

    swing = [130 - 40 * math.cos(2 * math.pi * n / 50) for n in range(205)]
    sway = [98 + 18 * max(0.0, math.sin(math.pi * (n % 50 - 12) / 16)) if 12 <= n % 50 < 28 else 98 for n in range(205)]
    assert reps([frame(a, b) for a, b in zip(swing, sway)]) == 4
    assert reps([frame(95, b) for b in sway]) == 0
    # A leg that rests at 107 degrees looks as if it was moving out all the time.
    lifts = "LRRLRRLR"
    assert reps([frame(*(107 + (170 - 107) * math.sin(math.pi * (n % 40) / 40) ** 2 if lifts[n // 40] == leg else 107
                         for leg in "LR")) for n in range(320)] + [frame(95, 95)] * 5) == 8
    for far_conf in (1.0, 0.2):   # one side hidden, as seen from the side
        assert reps([frame(a, 95, far_conf=far_conf) for a in swing]) == 4
        assert reps([frame(a, 95, 200 * math.sin(math.pi * (n % 50) / 50), far_conf)
                     for n, a in enumerate(swing)]) == 0


def test_no_lean_hint_while_the_arms_hang():
    tracker = BicepCurlTracker(debounce_frames=1)
    assert tracker.update(make_curl_frame(170.0, backward_lean_deg=22.0)).compensations["backward_trunk_lean"] is False
    assert tracker.update(make_curl_frame(100.0, backward_lean_deg=22.0)).compensations["backward_trunk_lean"] is True


def test_raising_the_arm_while_standing_up_is_not_counted():
    angles = [10, 60, 110, 150, 150, 150, 110, 60, 10]
    def shifted(angle, rise):
        return {k: (v[0], v[1] - rise, *v[2:]) for k, v in make_shoulder_frame(abduction_deg=angle).items()}
    for rise, expected in ((0, 1), (30, 0)):
        tracker = ShoulderAbductionTracker(debounce_frames=1)
        assert [tracker.update(shifted(a, rise * n)) for n, a in enumerate(angles)][-1].reps == expected


def test_seated_knee_extension_trunk_recline():
    """Verify seated knee extension detects trunk recline cheating."""
    tracker = SeatedKneeExtensionTracker(debounce_frames=1)
    recline_frame = make_knee_ext_frame(130.0, trunk_recline_deg=28.0)
    res = tracker.update(recline_frame)
    assert "trunk_recline" in res.active_compensations


def test_tracker_reset_functionality():
    """Requirement (g): Verify reset clears count, angles, stages, and compensations."""
    trackers: list[BaseExerciseTracker] = [
        SquatRehabTracker(debounce_frames=1),
        ShoulderAbductionTracker(debounce_frames=1),
        BicepCurlTracker(debounce_frames=1),
        SeatedKneeExtensionTracker(debounce_frames=1),
    ]

    for tr in trackers:
        # Simulate an action to mutate state
        tr.count = 5
        tr.stage = "active"
        tr.active_compensations = ["dummy_comp"]
        tr.form_score = 40.0
        tr.min_angle = 30.0
        tr.max_angle = 170.0
        tr.rom_achieved = 140.0

        tr.reset()

        assert tr.count == 0
        assert tr.stage in ("standing", "rest", "extended", "seated_90")
        assert len(tr.active_compensations) == 0
        assert tr.form_score in (100.0, None)  # squat has no score


def test_corrupted_and_missing_keypoints_robustness():
    """Ensure zero crashes and proper invalid rejection (valid=False, score=None, status='INVALID') on bad input."""
    trackers: list[BaseExerciseTracker] = [
        SquatRehabTracker(),
        ShoulderAbductionTracker(),
        BicepCurlTracker(),
        SeatedKneeExtensionTracker(),
    ]

    corrupted_inputs = [
        None,
        [],
        {},
        [None] * 17,
        [(float("nan"), float("nan"), 0.0)] * 17,
        [(float("inf"), 100.0, 1.0)] * 17,
        {0: {"x": "invalid", "y": None}},
        {"keypoints": []},
    ]

    for tr in trackers:
        for bad_input in corrupted_inputs:
            res = tr.update(bad_input)
            assert isinstance(res, ExerciseResult)
            assert res.valid is False
            assert res.score is None, "Score must be None when valid=False, never 100!"
            assert res.status == "INVALID", f"Expected INVALID, got {res.status}"
            assert isinstance(res.stage, str)
            assert isinstance(res.count, int)
            assert isinstance(res.active_compensations, list)
            assert isinstance(res.feedback, list)
            assert len(res.feedback) > 0
            assert all(v is None for v in res.compensations.values())


def test_exercise_result_dataclass_fields():
    """Verify all new ExerciseResult fields exist and conform to the data contract."""
    res = ExerciseResult(
        exercise_name="squat",
        reps=2,
        phase="standing",
        current_rom_deg=175.0,
        peak_rom_deg=85.0,
        status="NORMAL",
        valid=True,
        score=95.0,
        compensations={"knee_valgus": False},
        metrics={"knee_angle_deg": 175.0},
        feedback=["Good form"],
    )
    assert res.exercise_name == "squat"
    assert res.reps == 2
    assert res.phase == "standing"
    assert res.current_rom_deg == 175.0
    assert res.peak_rom_deg == 85.0
    assert res.status == "NORMAL"
    assert res.valid is True
    assert res.score == 95.0
    assert res.compensations == {"knee_valgus": False}
    assert res.metrics == {"knee_angle_deg": 175.0}
    assert res.feedback == ["Good form"]
    # Test backward compatibility aliases
    assert res.count == 2
    assert res.stage == "standing"
    assert res.current_angle == 175.0
    assert res.form_score == 95.0


def test_blazepose_33_real_topology_input():
    """Verify trackers correctly process real BlazePose-33 index ordering."""
    from topology import PoseJoints

    # Construct standard BlazePose-33 list where 11=L_SH, 23=L_HIP, 25=L_KNEE, 27=L_ANKLE, 29=L_HEEL, 31=L_TOE
    pts33 = [[0.0, 0.0, 0.0] for _ in range(33)]
    # Shoulder
    pts33[11] = [350.0, 180.0, 0.95]
    pts33[12] = [250.0, 180.0, 0.95]
    # Arm
    pts33[13] = [350.0, 280.0, 0.95]
    pts33[14] = [250.0, 280.0, 0.95]
    pts33[15] = [350.0, 380.0, 0.95]
    pts33[16] = [250.0, 380.0, 0.95]
    # Hip
    pts33[23] = [340.0, 340.0, 0.95]
    pts33[24] = [260.0, 340.0, 0.95]
    # Knee
    pts33[25] = [340.0, 470.0, 0.95]
    pts33[26] = [260.0, 470.0, 0.95]
    # Ankle
    pts33[27] = [340.0, 600.0, 0.95]
    pts33[28] = [260.0, 600.0, 0.95]
    # Heel & Toe
    pts33[29] = [340.0, 610.0, 0.95]
    pts33[30] = [260.0, 610.0, 0.95]
    pts33[31] = [340.0, 620.0, 0.95]
    pts33[32] = [260.0, 620.0, 0.95]

    joints = PoseJoints.from_pose(pts33)
    assert joints.topology == "blazepose33"
    assert joints.left_shoulder is not None and joints.left_shoulder.x == 350.0
    assert joints.left_hip is not None and joints.left_hip.x == 340.0
    assert joints.left_knee is not None and joints.left_knee.x == 340.0
    assert joints.left_heel is not None and joints.left_heel.y == 610.0
    assert joints.left_foot_index is not None and joints.left_foot_index.y == 620.0

    # Pass 33-point pose to SquatRehabTracker
    tracker = SquatRehabTracker(debounce_frames=1)
    res = tracker.update(pts33)
    assert res.valid is True
    assert res.status == "COUNTING"
    assert res.phase == "standing"

    # Pass 33-point pose to ShoulderAbductionTracker
    sh_tracker = ShoulderAbductionTracker(debounce_frames=1)
    res_sh = sh_tracker.update(pts33)
    assert res_sh.valid is True
    assert res_sh.status == "NORMAL"
    assert res_sh.score == 100.0


def test_no_false_perfect_score_on_partial_joints():
    """Verify that occluded keypoints produce valid=False and score=None (no false 100)."""
    tracker = SquatRehabTracker()
    # Missing ankles (only hip and knee present)
    partial_kpts = {
        11: (340.0, 340.0, 1.0),
        13: (340.0, 470.0, 1.0),
        # 15: left_ankle is missing
    }
    res = tracker.update(partial_kpts)
    assert res.valid is False
    assert res.status == "INVALID"
    assert res.score is None
    assert any("缺少" in msg or "Missing" in msg for msg in res.feedback)


def test_compensation_joints_missing_status_unknown_and_no_false_100():
    """Requirement 1 & 6: When primary movement joints exist but compensation joints are missing:
    Assert status == 'UNKNOWN', score is None, compensations contains None (preventing false 100)."""
    # 1. Shoulder Abduction: primary arm exists (left hip, shoulder, elbow), but opposite shoulder is missing
    sh_tracker = ShoulderAbductionTracker(side="left")
    kpts_sh = {
        COCO_L_HIP: (340.0, 340.0, 1.0),
        COCO_L_SHOULDER: (350.0, 180.0, 1.0),
        COCO_L_ELBOW: (350.0, 280.0, 1.0),
        # COCO_R_SHOULDER is missing -> cannot calculate shoulder_shrug or trunk_lean
    }
    res_sh = sh_tracker.update(kpts_sh)
    assert res_sh.valid is True
    assert res_sh.current_rom_deg is not None
    assert res_sh.status == "UNKNOWN"
    assert res_sh.score is None
    assert res_sh.compensations["shoulder_shrug"] is None
    assert res_sh.compensations["lateral_trunk_lean"] is None
    assert any("代偿" in msg or "Compensation" in msg for msg in res_sh.feedback)

    # 3. Bicep Curl: arm exists, but torso points missing
    curl_tracker = BicepCurlTracker(side="left")
    kpts_curl = {
        COCO_L_SHOULDER: (350.0, 180.0, 1.0),
        COCO_L_ELBOW: (350.0, 280.0, 1.0),
        COCO_L_WRIST: (350.0, 380.0, 1.0),
        # Hips missing -> backward_trunk_lean cannot be computed
    }
    res_curl = curl_tracker.update(kpts_curl)
    assert res_curl.valid is True
    assert res_curl.status == "UNKNOWN"
    assert res_curl.score is None
    assert res_curl.compensations["backward_trunk_lean"] is None

    # 4. Knee Extension: leg exists, but torso points missing
    ke_tracker = SeatedKneeExtensionTracker(side="left")
    kpts_ke = {
        COCO_L_HIP: (350.0, 340.0, 1.0),
        COCO_L_KNEE: (350.0, 450.0, 1.0),
        COCO_L_ANKLE: (350.0, 560.0, 1.0),
        # Shoulders missing -> trunk_recline cannot be computed
    }
    res_ke = ke_tracker.update(kpts_ke)
    assert res_ke.valid is True
    assert res_ke.status == "UNKNOWN"
    assert res_ke.score is None
    assert res_ke.compensations["trunk_recline"] is None


def test_occluded_frame_clears_current_rom_and_resets_debounce_streak():
    """Requirement 4 & 6: When an occluded/invalid frame occurs:
    1. current_rom_deg is cleared to None (peak_rom_deg is preserved).
    2. DebounceFilter resets consecutive streak so evidence does not leak across occlusions."""
    tracker = ShoulderAbductionTracker(debounce_frames=3, side="left")

    # Step 1: Feed valid frame with arm elevated ~60 deg
    f_valid = make_shoulder_frame(abduction_deg=60.0, shrug=False)
    for _ in range(4):
        res1 = tracker.update(f_valid)
    assert res1.valid is True
    assert res1.current_rom_deg is not None
    assert tracker.current_rom_deg is not None
    tracker.peak_rom_deg = 60.0
    saved_peak = tracker.peak_rom_deg

    # Step 2: Feed occluded / empty frame
    res2 = tracker.update({})
    assert res2.valid is False
    assert res2.status == "INVALID"
    assert res2.score is None
    assert tracker.current_rom_deg is None
    assert res2.current_rom_deg is None
    # Peak ROM is preserved
    assert tracker.peak_rom_deg == saved_peak

    # Step 3: Test debounce filter streak interruption across occlusions
    tracker.reset()
    f_shrug = make_shoulder_frame(abduction_deg=60.0, shrug=True)

    # Frame 1: shrug condition (streak = 1 / 3)
    res_s1 = tracker.update(f_shrug)
    assert res_s1.compensations["shoulder_shrug"] is False

    # Frame 2: shrug condition (streak = 2 / 3)
    res_s2 = tracker.update(f_shrug)
    assert res_s2.compensations["shoulder_shrug"] is False

    # Frame 3: Occlusion interruption!
    res_occ = tracker.update({})
    assert res_occ.valid is False
    assert res_occ.compensations["shoulder_shrug"] is None

    # Frame 4: Recovery with shrug condition.
    # If streak was not reset, this 3rd shrug frame would prematurely trigger compensation!
    # With correct reset, streak is 1 / 3, so compensation must NOT be triggered.
    res_s3 = tracker.update(f_shrug)
    assert res_s3.compensations["shoulder_shrug"] is False
    assert res_s3.status != "COMPENSATION DETECTED"

    # Frame 5: streak = 2 / 3
    tracker.update(f_shrug)
    # Frame 6: streak = 3 / 3 -> Now triggers!
    res_s5 = tracker.update(f_shrug)
    assert res_s5.compensations["shoulder_shrug"] is True
    assert res_s5.status == "COMPENSATION DETECTED"


def test_non_standard_topology_rejection():
    """Requirement 5: Sequences of non-standard length are not silently treated as COCO."""
    from topology import PoseJoints

    # Length 5 (neither 17 nor 33)
    seq5 = [[100.0, 100.0, 1.0] for _ in range(5)]
    joints5 = PoseJoints.from_pose(seq5)
    assert joints5.topology == "unknown"

    tracker = ShoulderAbductionTracker()
    res = tracker.update(seq5)
    assert res.valid is False
    assert res.status == "INVALID"


def test_compensation_missing_and_detected_coexistence():
    """Verify that when a confirmed compensation exists alongside missing compensation joints:
    1. status == 'COMPENSATION DETECTED'
    2. score is None (incomplete metrics must not yield a false numeric score)."""
    # 1. Bicep Curl: left arm exists with significant elbow flare, but hips are missing (trunk lean is None)
    curl_tracker = BicepCurlTracker(side="left", debounce_frames=1)
    kpts_curl = {
        COCO_L_SHOULDER: (350.0, 180.0, 1.0),
        COCO_L_ELBOW: (450.0, 280.0, 1.0),   # 100px outward flare
        COCO_L_WRIST: (450.0, 200.0, 1.0),
        # Hips missing -> backward_trunk_lean is None
    }
    res_curl = curl_tracker.update(kpts_curl)
    assert res_curl.valid is True
    assert res_curl.compensations["elbow_flare"] is True
    assert res_curl.compensations["backward_trunk_lean"] is None
    assert res_curl.status == "COMPENSATION DETECTED"
    assert res_curl.score is None

    # 3. Shoulder Abduction: shrug compensation detected, but hips missing -> lateral_trunk_lean is None
    sh_tracker = ShoulderAbductionTracker(side="left", debounce_frames=1)
    kpts_sh = {
        COCO_L_SHOULDER: (350.0, 150.0, 1.0),  # elevated shoulder -> shrug > 10°
        COCO_R_SHOULDER: (250.0, 180.0, 1.0),
        COCO_L_ELBOW: (350.0, 260.0, 1.0),
        COCO_L_HIP: (350.0, 340.0, 1.0),
        # Right hip missing -> lateral trunk lean is None
    }
    res_sh = sh_tracker.update(kpts_sh)
    assert res_sh.valid is True
    assert res_sh.compensations["shoulder_shrug"] is True
    assert res_sh.compensations["lateral_trunk_lean"] is None
    assert res_sh.status == "COMPENSATION DETECTED"
    assert res_sh.score is None


def test_geometric_degeneracy_resets_tracker_and_invalidates():
    """Verify that when required keypoints exist but are geometrically coincident/degenerate:
    1. current_rom_deg is cleared to None.
    2. valid is False, status == 'INVALID', score is None.
    3. Stage debounce filter is reset.
    4. Feedback warns about geometric degeneracy."""
    # 1. Shoulder Abduction: shoulder and elbow are coincident
    tracker_sh = ShoulderAbductionTracker(side="left", debounce_frames=2)
    # Prime tracker with a valid frame first
    valid_frame = make_shoulder_frame(abduction_deg=50.0)
    res_prime = tracker_sh.update(valid_frame)
    assert res_prime.valid is True
    assert res_prime.current_rom_deg is not None

    degenerate_sh = {
        COCO_L_HIP: (350.0, 340.0, 1.0),
        COCO_L_SHOULDER: (350.0, 180.0, 1.0),
        COCO_L_ELBOW: (350.0, 180.0, 1.0),  # Exactly coincident with shoulder!
    }
    res_degen_sh = tracker_sh.update(degenerate_sh)
    assert res_degen_sh.valid is False
    assert res_degen_sh.status == "INVALID"
    assert res_degen_sh.score is None
    assert res_degen_sh.current_rom_deg is None
    assert tracker_sh.current_rom_deg is None
    assert tracker_sh.arms.limbs["left"].filter.consecutive_true == 0
    assert tracker_sh.arms.limbs["left"].filter.consecutive_false == 0
    assert any("退化" in msg or "coincident" in msg.lower() or "degenerate" in msg.lower() for msg in res_degen_sh.feedback)

    # 2. Squat: hip, knee, ankle coincident
    tracker_sq = SquatRehabTracker(debounce_frames=2)
    degenerate_sq = {
        COCO_L_HIP: (340.0, 400.0, 1.0),
        COCO_L_KNEE: (340.0, 400.0, 1.0),   # Coincident with hip!
        COCO_L_ANKLE: (340.0, 600.0, 1.0),
    }
    res_degen_sq = tracker_sq.update(degenerate_sq)
    assert res_degen_sq.valid is False
    assert res_degen_sq.status == "INVALID"
    assert res_degen_sq.score is None
    assert res_degen_sq.current_rom_deg is None
    assert tracker_sq.stage_filter.consecutive_true == 0
    assert tracker_sq.stage_filter.consecutive_false == 0

    # 3. Bicep Curl: shoulder and elbow coincident
    tracker_curl = BicepCurlTracker(side="left")
    degenerate_curl = {
        COCO_L_SHOULDER: (350.0, 200.0, 1.0),
        COCO_L_ELBOW: (350.0, 200.0, 1.0),
        COCO_L_WRIST: (350.0, 300.0, 1.0),
    }
    res_degen_curl = tracker_curl.update(degenerate_curl)
    assert res_degen_curl.valid is False
    assert res_degen_curl.status == "INVALID"
    assert res_degen_curl.score is None
    assert res_degen_curl.current_rom_deg is None

    # 4. Knee Extension: knee and ankle coincident
    tracker_ke = SeatedKneeExtensionTracker(side="left")
    degenerate_ke = {
        COCO_L_HIP: (350.0, 300.0, 1.0),
        COCO_L_KNEE: (350.0, 450.0, 1.0),
        COCO_L_ANKLE: (350.0, 450.0, 1.0),
    }
    res_degen_ke = tracker_ke.update(degenerate_ke)
    assert res_degen_ke.valid is False
    assert res_degen_ke.status == "INVALID"
    assert res_degen_ke.score is None
    assert res_degen_ke.current_rom_deg is None


def test_nested_point_sequence_boundary_rejection():
    """Verify that nested point sequences of length 51 or 99 are NOT misidentified as flat arrays."""
    from topology import Point3D, PoseJoints

    # 51 nested point lists: should be rejected as unknown, NOT parsed as 17 points
    seq51_nested = [[100.0, 200.0, 1.0] for _ in range(51)]
    joints51 = PoseJoints.from_pose(seq51_nested)
    assert joints51.topology == "unknown"

    tracker = SquatRehabTracker()
    res51 = tracker.update(seq51_nested)
    assert res51.valid is False
    assert res51.status == "INVALID"

    # 99 nested point lists: should be rejected as unknown, NOT parsed as 33 points
    seq99_nested = [[100.0, 200.0, 1.0] for _ in range(99)]
    joints99 = PoseJoints.from_pose(seq99_nested)
    assert joints99.topology == "unknown"

    res99 = tracker.update(seq99_nested)
    assert res99.valid is False
    assert res99.status == "INVALID"

    # Flat numeric array of 51 floats: should correctly be recognized as flat coco17
    flat51 = [100.0] * 51
    joints_flat51 = PoseJoints.from_pose(flat51)
    assert joints_flat51.topology == "coco17"

    # Flat numeric array of 99 floats: should correctly be recognized as flat blazepose33
    flat99 = [100.0] * 99
    joints_flat99 = PoseJoints.from_pose(flat99)
    assert joints_flat99.topology == "blazepose33"
