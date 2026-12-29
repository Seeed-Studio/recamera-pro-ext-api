"""Directed line crossing with hysteresis: `LineCrossing` takes one track point at a
time, `LineCounter` applies it to tracks and keeps the counts.

The rule of the `line_cross` analyzer in https://github.com/Seeed-Solution/retail-vision,
held to the same fixtures (kit/tests/fixtures/line_cross_*.json). `confirm_s`
is the one addition: a box that jumps across the line for a frame or two, which
is what an occluded person looks like, is not a crossing.
"""
from __future__ import annotations

import math
from typing import Dict, List, Optional, Sequence, Tuple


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


class LineCounter:
    """Directed entry/exit counting across a finite normalised segment a->b.

    A left->right crossing (cross-product sign +1) counts as an ENTRY when
    `ab_in` is True, else an EXIT; the sign flips for the opposite direction. A
    crossing counts once the foot point has been on the other side for
    `confirm_s`, so a person who stands on the line, or whose box is cut short
    for a frame or two, is not counted again and again.

    Pass `Tracker.all_tracks()`, the frame time and `Tracker.removed_ids` to
    `update`. A lost track then moves on at its last velocity for up to
    `coast_s`, and a person hidden while crossing still counts. With the visible
    tracks alone, that person is counted when they come back on the other side.
    """

    band = 0.01             # no side change this close to the line
    confirm_s = 0.2
    coast_s = 3.0
    forget_s = 15.0         # used when the caller does not pass removed_ids

    def __init__(self, a: Optional[Sequence[float]] = None,
                 b: Optional[Sequence[float]] = None, ab_in: bool = True) -> None:
        self.a: Optional[Tuple[float, float]] = None
        self.b: Optional[Tuple[float, float]] = None
        self.ab_in = bool(ab_in)
        self.entry_count = 0
        self.exit_count = 0
        if a is not None and b is not None:
            self.set_line(a, b, ab_in)

    def set_line(self, a: Sequence[float], b: Sequence[float],
                 ab_in: bool = True) -> None:
        self.a = (float(a[0]), float(a[1]))
        self.b = (float(b[0]), float(b[1]))
        self.ab_in = bool(ab_in)
        self._crossing = LineCrossing(self.a, self.b, band=self.band,
                                      confirm_s=self.confirm_s, min_track_frames=1)
        self._seen: Dict[int, float] = {}

    @property
    def enabled(self) -> bool:
        return self.a is not None and self.b is not None

    def update(self, tracks: Sequence, t: Optional[float] = None,
               removed_ids: Optional[Sequence[int]] = None) -> List[dict]:
        """Test every track for a crossing this frame. Returns a list of
        {"track_id","dir"} events ("in"/"out") and updates the counters."""
        events: List[dict] = []
        if not self.enabled:
            return events
        if t is None:
            t = max((tr.last_seen for tr in tracks), default=0.0)
        if removed_ids is None:
            removed_ids = [i for i, seen in self._seen.items() if t - seen > self.forget_s]
        for tid in removed_ids:
            self._seen.pop(tid, None)
            self._crossing.remove(tid, t)
        for tr in tracks:
            x, y = tr.foot
            if tr.lost_frames > 0:
                lost_s = t - tr.last_seen
                if lost_s > self.coast_s:
                    continue
                x += tr.velocity_x * lost_s
                y += tr.velocity_y * lost_s
            self._seen[tr.track_id] = t
            d = self._crossing.update(tr.track_id, x, y, t)
            if d == 0:
                continue
            is_in = (d > 0) == self.ab_in
            if is_in:
                self.entry_count += 1
            else:
                self.exit_count += 1
            events.append({"track_id": tr.track_id,
                           "dir": "in" if is_in else "out"})
        return events
