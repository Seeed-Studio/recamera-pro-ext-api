"""Tracker velocity for objects that are missed on some frames.

Run: `python3 -m pytest kit/tests/test_tracker_velocity.py -q`
"""
from kit.logic.tracker import Tracker

FPS = 15.0
STEP = 0.006                      # of the frame width, per frame
WALK_PX_S = STEP * 640 * FPS      # 57.6 px/s in the nominal 640 frame


def walk(seen, frames):
    """Speeds and ids of one person walking right, detected on `seen` frames only."""
    tracker = Tracker()
    speeds, ids = [], set()
    for i in range(frames):
        cx = 100 + STEP * i * 1000
        dets = [{"box": [cx - 60, 300, cx + 60, 700], "score": 0.9}] if i in seen else []
        for track in tracker.update(dets, i / FPS, 1000, 1000):
            speeds.append(track.speed_px_s)
            ids.add(track.track_id)
    return speeds, ids


def test_one_gap_does_not_raise_the_speed():
    speeds, ids = walk(set(range(60)) - set(range(30, 35)), 60)
    assert max(speeds) <= WALK_PX_S * 1.001
    assert ids == {1}


def test_every_third_frame_detected_reads_the_same_speed():
    speeds, ids = walk(set(range(0, 91, 3)), 91)
    assert max(speeds) <= WALK_PX_S * 1.001
    assert speeds[-1] > WALK_PX_S * 0.95
    assert ids == {1}
