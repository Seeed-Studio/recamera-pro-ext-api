"""LineCrossing against the shared fixtures, and LineCounter on tracks.

Run: `python3 -m pytest kit/tests/test_line_counter.py -q`
"""
import json
import pathlib

import pytest

from kit.logic.line_crossing import LineCrossing
from kit.logic.tracker import Tracker
from kit.logic.zones import LineCounter

FIXTURES = sorted((pathlib.Path(__file__).parent / "fixtures").glob("line_*.json"))


@pytest.mark.parametrize("path", FIXTURES, ids=lambda p: p.stem)
def test_fixture(path):
    data = json.loads(path.read_text())
    config = dict(data["config"])
    (line,) = config.pop("lines")
    crossing = LineCrossing(line["a"], line["b"], **config)
    events = []
    for frame in data["frames"]:
        now = frame["t"]
        for tr in frame["tracks"]:
            lost_s = now - tr["last_seen"] if tr["misses"] else 0.0
            d = crossing.update(tr["track_id"], tr["cx"] + tr.get("vx", 0.0) * lost_s,
                                tr["cy"] + tr["h"] / 2 + tr.get("vy", 0.0) * lost_s, now)
            if d:
                events.append((frame["seq"], tr["track_id"], "forward" if d > 0 else "backward"))
        for tid in frame.get("removed", []):
            crossing.remove(tid, now)
    assert events == [(e["seq"], e["track_id"], e["fields"]["direction"])
                      for e in data["expect_events"]]


def walk(foot_y, visible_only=False):
    """(entries, exits) for one person with feet at foot_y[i] on frame i, 15 fps; None is a miss."""
    tracker, line = Tracker(), LineCounter((0.1, 0.6), (0.9, 0.6))
    for i, y in enumerate(foot_y):
        t = 1 + i / 15
        dets = [] if y is None else [{"box": [440, (y - 0.4) * 1000, 560, y * 1000], "score": 0.9}]
        visible = tracker.update(dets, t, 1000, 1000)
        if visible_only:
            line.update(visible)
        else:
            line.update(tracker.all_tracks(), t, tracker.removed_ids)
    return line.entry_count, line.exit_count


UP = [0.75 - 0.01 * i for i in range(30)]


@pytest.mark.parametrize("visible_only", [False, True])
def test_counts(visible_only):
    assert walk(UP, visible_only) == (1, 0)
    assert walk(UP[::-1], visible_only) == (0, 1)
    standing = UP[:15] + [0.6 + 0.03 * (-1) ** i for i in range(60)] + UP[15:]
    assert walk(standing, visible_only) == (1, 0)
    assert walk([0.7] * 10 + [0.55] * 2 + [0.7] * 20, visible_only) == (0, 0)
    assert walk(UP[:12] + [None] * 8 + UP[20:], visible_only) == (1, 0)
