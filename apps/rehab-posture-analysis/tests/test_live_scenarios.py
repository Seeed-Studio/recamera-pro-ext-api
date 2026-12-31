"""Subject handling and event output on synthetic multi-person pose streams."""
from __future__ import annotations

import importlib.util
import math
import os
import sys

import pytest

BASE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
# The app is in the parent directory, or in its rehab/ subdirectory.
HERE = BASE if os.path.exists(os.path.join(BASE, "app.py")) else os.path.join(BASE, "rehab")
ROOT = os.environ.get("RECAMERA_EXT_ROOT") or os.path.dirname(os.path.dirname(BASE))  # kit/ and market/ live here
for path in (ROOT, HERE):
    if path not in sys.path:
        sys.path.insert(0, path)

_spec = importlib.util.spec_from_file_location("rehab_posture_app", os.path.join(HERE, "app.py"))
rehab_app = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(rehab_app)
RehabPostureAnalysisApp = rehab_app.RehabPostureAnalysisApp

W, H, FPS = 640, 480, 25.0
PERIOD = 50  # frames per curl
LEFT_RIGHT = [(1, 4), (2, 5), (3, 6), (7, 8), (9, 10)] + [(i, i + 1) for i in range(11, 33, 2)]


def person(frame, side="left", x=200.0, scale=1.0, score=0.9, curling=True, lag=0):
    """Standing person seen from the front; `side` arm curls 170 -> 40 -> 170 deg.

    With `side` "both" the right arm does the same `lag` frames later.
    """
    pts = [[x, 60.0, 0.9] for _ in range(33)]

    def put(i, dx, y):
        pts[i] = [x + dx * scale, 40 + y * scale, 0.9]

    for sign, base in ((1, 11), (-1, 12)):
        put(base, sign * 40, 60)
        put(base + 2, sign * 45, 130)
        put(base + 4, sign * 48, 200)
        for hand in (6, 8, 10):
            put(base + hand, sign * 48, 210)
        put(base + 12, sign * 28, 200)
        put(base + 14, sign * 30, 280)
        put(base + 16, sign * 30, 360)
        put(base + 18, sign * 28, 370)
        put(base + 20, sign * 36, 372)
    for name, sign, base, late in (("left", 1, 11, 0), ("right", -1, 12, lag)):
        if not curling or side not in (name, "both"):
            continue
        angle = math.radians(105 + 65 * math.cos(2 * math.pi * max(0, frame - late) / PERIOD))
        put(base + 4, sign * (45 + 70 * math.sin(angle)), 130 - 70 * math.cos(angle))
    xs, ys = [p[0] for p in pts], [p[1] for p in pts]
    return {"box": [min(xs), min(ys), max(xs), max(ys)], "score": score, "keypoints": pts}


def play(frames, exercise="bicep_curl"):
    app = RehabPostureAnalysisApp()
    app.setup({"exercise": exercise, "simulate": False, "min_conf": 0.4, "debounce_frames": 3})
    out = []
    for n, people in enumerate(frames):
        res = app.step(app._select_tracked_subject(people, n / FPS, W, H), frame_size=(W, H))
        out.append(app._build_event(res))
    return out


@pytest.mark.parametrize("side", ["left", "right"])
def test_either_arm_is_counted(side):
    events = play([[person(n, side)] for n in range(4 * PERIOD + 5)])
    assert events[-1]["reps"] == 4


@pytest.mark.parametrize("lag", [0, 6, 12])
def test_both_arms_together_count_once(lag):
    """Up to a quarter of the movement between the two sides."""
    events = play([[person(n, "both", lag=lag)] for n in range(4 * PERIOD + 20)])
    assert events[-1]["reps"] == 4


@pytest.mark.parametrize("lag", [PERIOD * 2 // 5, PERIOD // 2, PERIOD * 3 // 5])
def test_alternating_arms_count_separately(lag):
    """The next arm starts before the other one is back, so at no time are both straight."""
    frames = []
    for n in range(4 * PERIOD + 35):
        p, other = person(n, "both", lag=lag), person(0, "left")
        frames.append([p if n >= lag else dict(p, keypoints=[
            other["keypoints"][i] if i == 16 else k for i, k in enumerate(p["keypoints"])])])
    events = play(frames)
    assert events[-1]["reps"] == 8


def test_arm_kept_bent_does_not_stop_the_count():
    def frame(n):
        p = person(n, "left")
        p["keypoints"][16] = [p["keypoints"][14][0] - 30, p["keypoints"][14][1] - 60, 0.9]
        return [p]
    assert play([frame(n) for n in range(3 * PERIOD + 5)])[-1]["reps"] == 3


def test_bending_the_arm_while_walking_is_not_counted():
    sideways = [[person(n, x=100 + 3 * n)] for n in range(3 * PERIOD + 5)]
    closer = [[person(n, scale=0.4 + n / 125)] for n in range(2 * PERIOD)]
    assert play(sideways)[-1]["reps"] == 0
    assert play(closer)[-1]["reps"] == 0


def test_short_false_detection_is_not_shown():
    """A chair found for less than two seconds, again and again."""
    events = play([[person(n)] if n % 70 < 45 and n % 9 else [] for n in range(280)])
    assert all(not e["valid"] and e["reps"] == 0 and e["compensations"] == [] for e in events)


def test_first_repetition_counts_although_it_starts_before_the_confirmation():
    fast = [[person(2 * n)] for n in range(75)]   # one curl per second, from the first frame on
    events = play(fast)
    assert not events[48]["valid"] and events[52]["valid"]
    assert events[52]["reps"] == 2 and events[-1]["reps"] >= 2


def test_new_person_is_found_right_after_a_false_detection():
    chair = person(0, x=520, scale=0.4, curling=False)
    events = play([[chair]] * 20 + [[person(n)] for n in range(PERIOD + 5)])
    assert events[20 + 51]["valid"] and events[-1]["reps"] == 1


def test_one_misplaced_frame_does_not_cancel_a_repetition():
    frames = [[person(n)] for n in range(4 * PERIOD + 5)]
    for n in range(PERIOD // 2, len(frames), PERIOD):
        for hip in (23, 24):
            frames[n][0]["keypoints"][hip][0] += 75
    assert play(frames)[-1]["reps"] == 4


@pytest.mark.parametrize("lag", [0, 3])
def test_second_arm_hidden_at_the_start_still_counts_once(lag):
    frames = [[person(n, "both", lag=lag)] for n in range(4 * PERIOD + 10)]
    for n, people in enumerate(frames):
        if 9 <= n % PERIOD < 29:
            people[0]["keypoints"][16][2] = 0.1
    assert play(frames)[-1]["reps"] == 4


def test_second_bend_before_the_arm_is_straight_counts():
    """Both arms bend; the left one bends again at once, while the right one stays down."""
    def frame(n):
        p = person(n, "both")
        if n > 44:
            angle = math.radians(105 + 65 * math.cos(2 * math.pi * (n - 45 + 6) / 40))   # left: 143 -> 40 -> 170
            p["keypoints"][15] = [200 + 45 + 70 * math.sin(angle), 170 - 70 * math.cos(angle), 0.9]
            p["keypoints"][16] = person(0)["keypoints"][16]
        return [p]
    assert play([frame(n) for n in range(82)])[-1]["reps"] == 2


def test_growing_in_place_is_not_a_repetition():
    """Walking straight up to the camera: the hips stay where they are in the image, the body grows."""
    def frame(n):
        p = person(n, scale=0.5 + n / 60)
        hip = (p["keypoints"][23][1] + p["keypoints"][24][1]) / 2
        for point in p["keypoints"]:
            point[1] += 240 - hip
        return [p]
    assert play([frame(n) for n in range(PERIOD + 5)])[-1]["reps"] == 0


def test_range_of_the_finished_repetition_is_reported():
    def frame(n):
        p = person(n, "left")
        p["keypoints"][16] = [p["keypoints"][14][0] - 35, p["keypoints"][14][1] + 60, 0.9]   # resting at 150 degrees
        return [p]
    events = play([frame(n) for n in range(2 * PERIOD + 5)])
    second = next(e for e in events if e["reps"] == 2)
    assert second["peak_rom_deg"] > 90


def test_short_dropouts_do_not_keep_a_person_from_being_followed():
    events = play([[person(n)] if n % 20 else [] for n in range(4 * PERIOD + 5)])
    assert events[-1]["reps"] == 4


def test_clock_going_back_only_restarts_the_confirmation():
    app = RehabPostureAnalysisApp()
    app.setup({"exercise": "bicep_curl", "simulate": False, "debounce_frames": 3})
    for n in range(2 * PERIOD + 5):
        t = n / FPS + (1000 if n < 10 else 0)
        res = app.step(app._select_tracked_subject([person(n)], t, W, H), frame_size=(W, H))
    assert res["reps"] == 2


def test_exercise_changed_before_the_confirmation():
    app = RehabPostureAnalysisApp()
    app.setup({"exercise": "shoulder_abduction", "simulate": False, "debounce_frames": 3})
    for n in range(80):
        if n == 48:
            app.exercise = "bicep_curl"
            app.on_params_changed({"exercise"})
        res = app.step(app._select_tracked_subject([person(2 * n)], n / FPS, W, H), frame_size=(W, H))
    assert res["reps"] == 0   # the poses before the change belong to the other exercise


def test_nobody_in_view():
    events = play([[] for _ in range(30)])
    assert all(e["reps"] == 0 and not e["valid"] and e["status"] == "INVALID" for e in events)
    assert all(e["rom_deg"] is None and e["compensations"] == [] for e in events)


def test_bystander_with_higher_score_does_not_take_over():
    frames = [[person(n), person(n, x=480, scale=0.7, score=0.99, curling=False)]
              for n in range(3 * PERIOD + 5)]
    assert play(frames)[-1]["reps"] == 3


def test_count_survives_short_occlusion_with_bystander_visible():
    bystander = person(0, x=480, scale=0.7, score=0.99, curling=False)
    hidden = range(2 * PERIOD, 2 * PERIOD + 10)  # arm extended here, so no rep is lost
    frames = [([] if n in hidden else [person(n)]) + [bystander] for n in range(4 * PERIOD + 5)]
    events = play(frames)
    assert [events[n]["valid"] for n in hidden] == [False] * 10
    assert events[-1]["reps"] == 4


def test_count_restarts_after_subject_left_for_good():
    frames = [[person(n)] for n in range(2 * PERIOD + 5)] + [[] for _ in range(100)]
    frames += [[person(n, x=430)] for n in range(PERIOD + 5)]
    events = play(frames)
    assert events[2 * PERIOD + 50]["reps"] == 2
    assert events[-1]["reps"] == 1


def test_occluded_arm_reports_invalid_and_keeps_count():
    frames = [[person(n)] for n in range(PERIOD + 5)]
    masked = person(0)
    for i in (13, 14, 15, 16):
        masked["keypoints"][i][2] = 0.1
    events = play(frames + [[masked]] * 10)
    assert events[-1]["reps"] == 1 and events[-1]["valid"] is False


def test_mirrored_pose_gives_the_same_count():
    def mirror(p):
        k = [[W - x, y, c] for x, y, c in p["keypoints"]]
        for a, b in LEFT_RIGHT:
            k[a], k[b] = k[b], k[a]
        x1, y1, x2, y2 = p["box"]
        return dict(p, box=[W - x2, y1, W - x1, y2], keypoints=k)

    frames = [[person(n)] for n in range(3 * PERIOD + 5)]
    assert play(frames)[-1]["reps"] == play([[mirror(f[0])] for f in frames])[-1]["reps"] == 3


def test_edge_marks_each_new_rep_once():
    events = play([[person(n)] for n in range(3 * PERIOD + 5)])
    changed = [n for n in range(1, len(events)) if events[n]["reps"] != events[n - 1]["reps"]]
    assert len(changed) == 3 and all(events[n]["edge"] for n in changed)
    assert sum(e["edge"] for e in events) < 10
