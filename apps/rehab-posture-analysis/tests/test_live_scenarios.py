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


def person(frame, side="left", x=200.0, scale=1.0, score=0.9, curling=True):
    """Standing person seen from the front; `side` arm curls 170 -> 40 -> 170 deg."""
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
    if curling:
        angle = math.radians(105 + 65 * math.cos(2 * math.pi * frame / PERIOD))
        sign, base = (1, 11) if side == "left" else (-1, 12)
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
