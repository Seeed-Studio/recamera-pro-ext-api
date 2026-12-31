"""Squat counting and hints from metric landmarks of a synthetic body seen from any side."""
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

from exercises.squat import SquatRehabTracker, WorldPose
from topology import BLAZEPOSE_33_INDICES

REP = [170, 150, 130, 110, 90, 90, 110, 130, 150, 170]


def body(knee_deg=170.0, view=0.0, lean=10.0, heel=0.0):
    """Pose mapping for a symmetric squat; `view` 0 = front, 90 = side, 180 = back."""
    bend = math.radians(180 - knee_deg)
    points = {}
    lean = math.radians(lean)
    for side, x in (("left", 0.12), ("right", -0.12)):   # forward = -z, towards the camera in a front view
        points[f"{side}_hip"] = (x, 0.0, 0.0)
        points[f"{side}_knee"] = (x, 0.4 * math.cos(bend / 2), -0.4 * math.sin(bend / 2))
        points[f"{side}_ankle"] = (x, 0.8 * math.cos(bend / 2), 0.0)
        floor = 0.8 * math.cos(bend / 2) + 0.05
        points[f"{side}_heel"] = (x, floor - heel, 0.05)
        points[f"{side}_foot_index"] = (x, floor, -0.15)
        points[f"{side}_shoulder"] = (x * 1.5, -0.5 * math.cos(lean), -0.5 * math.sin(lean))
    c, s = math.cos(math.radians(view)), math.sin(math.radians(view))
    world = [[0.0, 0.0, 0.0] for _ in range(33)]
    keypoints = [[0.0, 0.0, 0.0] for _ in range(33)]
    for name, (x, y, z) in points.items():
        i = BLAZEPOSE_33_INDICES[name]
        world[i] = [x * c - z * s, y, x * s + z * c]
        keypoints[i] = [320 + 250 * world[i][0], 420 + 250 * (y - floor), 0.9]   # the feet stay on the floor
    return {"keypoints": keypoints, "world": world}


def play(frames, debounce=1):
    tracker = SquatRehabTracker(debounce_frames=debounce)
    return [tracker.update(f) for f in frames]


@pytest.mark.parametrize("view", [0, 45, 90, 135, 180, 270])
def test_counts_from_every_side(view):
    results = play([body(k, view) for k in REP * 3])
    assert results[-1].reps == 3
    assert not any(r.active_compensations for r in results)


def test_front_view_needs_world_landmarks():
    frames = [body(k, 0) for k in REP * 2]
    for frame in frames:
        del frame["world"]
    results = play(frames)
    assert results[-1].reps == 0
    assert results[-1].status == "COUNTING" and results[-1].compensations == {}


def test_shallow_bend_is_not_a_repetition():
    assert play([body(k, 0) for k in [170, 150, 130, 125, 130, 150, 170] * 3])[-1].reps == 0


def squat_with_lean(view, lean):
    return play([body(k, view, lean=lean if k <= 110 else 10) for k in REP])


@pytest.mark.parametrize("view", [0, 45, 90, 270])
def test_forward_lean_is_reported_from_front_and_side(view):
    assert any("excessive_trunk_lean" in r.active_compensations for r in squat_with_lean(view, 60))
    assert not any(r.active_compensations for r in squat_with_lean(view, 40))


@pytest.mark.parametrize("view", [135, 180])
def test_nothing_is_judged_from_behind(view):
    results = squat_with_lean(view, 60)
    assert results[-1].reps == 1
    assert all(r.compensations == {} and r.status == "COUNTING" for r in results)


def test_bending_over_with_straight_legs_is_not_a_lean_hint():
    results = play([body(k, 90, lean=80) for k in (170, 150, 135, 150, 170)])
    assert not any(r.active_compensations for r in results) and results[-1].reps == 0


def test_heels_and_knees_are_not_judged():
    assert set(play([body(90, 90, heel=0.1)])[0].compensations) == {"excessive_trunk_lean"}


def test_score_is_never_given():
    assert all(r.score is None for r in play([body(k, 90) for k in REP]))


def test_view_angle():
    for view, expected in ((0, 0), (30, 30), (90, 90), (150, 150), (180, 180)):
        assert WorldPose(body(170, view)["world"]).view_deg() == pytest.approx(expected, abs=0.1)


def test_bending_the_knees_on_the_way_to_a_chair_is_not_a_repetition():
    frames = [body(knee) for knee in REP]
    for n, frame in enumerate(frames):
        for point in frame["keypoints"]:
            point[0] += 20 * n
    assert play(frames)[-1].reps == 0


def test_a_foot_hidden_for_a_moment_does_not_cancel_a_wide_squat():
    frames = [body(knee) for knee in REP for _ in range(3)]
    for n, frame in enumerate(frames):
        for name, dx in (("left_ankle", 40), ("right_ankle", -40)):
            frame["keypoints"][BLAZEPOSE_33_INDICES[name]][0] += dx
        if 8 <= n < 19:
            frame["keypoints"][BLAZEPOSE_33_INDICES["right_ankle"]][2] = 0.1
    assert play(frames)[-1].reps == 1
