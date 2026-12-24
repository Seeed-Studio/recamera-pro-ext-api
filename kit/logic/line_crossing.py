"""Directed line crossing with hysteresis, one track point at a time.

`kit.logic.zones.LineCounter` applies it to tracks and keeps the counts.

The rule of the `line_cross` analyzer in https://github.com/Seeed-Solution/retail-vision,
held to the same fixtures (kit/tests/fixtures/line_cross_*.json). `confirm_s`
is the one addition: a box that jumps across the line for a frame or two, which
is what an occluded person looks like, is not a crossing.
"""
from __future__ import annotations

import math


class LineCrossing:
    def __init__(self, a, b, band=0.0, segment_margin=0.05, min_travel=0.02,
                 reborn_window_s=1.5, reborn_dist=0.05, min_track_frames=3, confirm_s=0.0):
        self.a, self.b = tuple(a), tuple(b)
        self.band = band                        # no side change this close to the line
        self.segment_margin = segment_margin    # tolerance past the ends of the segment
        self.min_travel = min_travel            # distance between two counts of one track
        self.reborn_window_s = reborn_window_s  # a new track this soon after a counted one
        self.reborn_dist = reborn_dist          # and this close to it inherits its state
        self.min_track_frames = min_track_frames
        self.confirm_s = confirm_s              # time on the new side before it counts
        self._tracks = {}
        self._lost = []

    def update(self, track_id, x, y, now):
        """+1 when the point crosses from the left of a->b to the right, -1 back, else 0."""
        tr = self._tracks.get(track_id)
        if tr is None:
            tr = self._tracks[track_id] = _Track()
            for lost in self._lost:
                if (now - lost[0] <= self.reborn_window_s
                        and math.hypot(x - lost[1], y - lost[2]) <= self.reborn_dist):
                    tr.side, tr.counted = lost[3], lost[4]
                    self._lost.remove(lost)
                    break
        tr.age += 1
        tr.last = (x, y)

        dx, dy = self.b[0] - self.a[0], self.b[1] - self.a[1]
        length = math.hypot(dx, dy)
        if length == 0:
            return 0
        rx, ry = x - self.a[0], y - self.a[1]
        distance = (dx * ry - dy * rx) / length
        if abs(distance) <= self.band:
            return 0
        side = 1 if distance > 0 else -1
        if tr.side in (0, side):
            tr.side = side
            tr.pending = None
            return 0
        if tr.pending is None:
            along = (rx * dx + ry * dy) / (length * length)
            if (not -self.segment_margin <= along <= 1 + self.segment_margin
                    or tr.age < self.min_track_frames or tr.counted == tr.side
                    or tr.counted_at and math.hypot(x - tr.counted_at[0],
                                                    y - tr.counted_at[1]) < self.min_travel):
                tr.side = side
                return 0
            tr.pending = (now, x, y)
        if now - tr.pending[0] < self.confirm_s:
            return 0
        tr.counted, tr.side = tr.side, side
        tr.counted_at, tr.pending = tr.pending[1:], None
        return tr.counted

    def remove(self, track_id, now):
        tr = self._tracks.pop(track_id, None)
        if tr and tr.counted:
            self._lost.append((now, *tr.last, tr.side, tr.counted))
        self._lost = [e for e in self._lost if now - e[0] <= self.reborn_window_s]


class _Track:
    __slots__ = ("side", "counted", "counted_at", "pending", "last", "age")

    def __init__(self):
        self.side = self.counted = self.age = 0
        self.counted_at = self.pending = self.last = None
