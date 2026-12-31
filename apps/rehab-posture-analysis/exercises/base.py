"""Base classes and data contracts for rehabilitation exercise trackers."""
from __future__ import annotations

import math
from abc import ABC, abstractmethod
from dataclasses import dataclass, field
from typing import Any, Callable, Dict, List, Mapping, Optional

try:
    from ..kinematics import DebounceFilter
    from ..topology import PoseJoints
except (ImportError, ValueError):
    from kinematics import DebounceFilter
    from topology import PoseJoints

# Per visible side: x and y of a joint and the length of the trunk on that side, in pixels.
Place = Mapping[str, tuple[float, float, float]]


def body_place(joints: PoseJoints, min_conf: float, base: str = "hip") -> Place:
    """Where the `base` joints are and how large the body looks. Sides that are hidden are left out."""
    place = {}
    for side in ("left", "right"):
        point, shoulder, hip = (joints.get_2d(f"{side}_{name}", min_conf) for name in (base, "shoulder", "hip"))
        if point is not None and shoulder is not None and hip is not None and math.dist(shoulder, hip) > 1e-6:
            place[side] = (*point, math.dist(shoulder, hip))
    return place


class InPlace:
    """Remembers whether the body stayed in one place during a movement.

    Walking up to the camera, standing up and sitting down also bend elbows and knees, but they move the hips
    (or the feet) and change how large the person looks.
    """

    MAX_SHIFT = 0.4     # of the trunk length
    MAX_SCALE = 1.4
    MIN_FRAMES = 3      # in a row, so that one misplaced joint does not matter

    def __init__(self, check_scale: bool = True) -> None:
        self._max_scale = self.MAX_SCALE if check_scale else math.inf
        self.begin()

    def begin(self) -> None:
        self.moved = False
        self._start: dict[str, tuple[float, float, float]] = {}
        self._frames = 0

    def update(self, place: Place) -> None:
        """Compare each side with its own start, so that a side coming in or out of view does not look like a move."""
        away = False
        for side, (x, y, size) in place.items():
            x0, y0, size0 = self._start.setdefault(side, (x, y, size))
            away |= (math.hypot(x - x0, y - y0) / size0 > self.MAX_SHIFT
                     or not 1 / self._max_scale < size / size0 < self._max_scale)
        self._frames = self._frames + 1 if away else 0
        self.moved |= self._frames >= self.MIN_FRAMES


class Limb:
    """Movement stage of one arm or leg."""

    def __init__(self, rest: str, debounce_frames: int) -> None:
        self.phase = rest
        self.angle: Optional[float] = None
        self.min_angle = self.max_angle = 0.0
        self.filter = DebounceFilter(trigger_frames=debounce_frames, recovery_frames=1)
        self.candidate: Optional[str] = None
        self.away = 0             # frames since it was last seen at rest
        self.same_rep = False     # the other side already counted this movement
        self.in_place = InPlace()

    def interrupt(self) -> None:
        """Drop a stage change that is not confirmed yet."""
        self.filter.reset()
        self.candidate = None


class LimbPair:
    """Counts repetitions of the left and the right limb separately.

    `stages` are (rest, moving out, end position, moving back); going from moving back to rest is a repetition.
    When both limbs move together, as in a two-handed curl, the pair counts once, even if one side lags behind:
    the second one is also on its way back, or was away for more than about half of the time. `next_stage(phase, angle, max_angle)` gives the stage for an angle; `furthest` (min or max)
    picks the limb that moved most.
    """

    def __init__(self, stages: tuple[str, str, str, str], next_stage: Callable[[str, float, float], str],
                 furthest: Callable[..., float], debounce_frames: int) -> None:
        self.stages = stages
        self._next_stage = next_stage
        self._furthest = furthest
        self._debounce_frames = debounce_frames
        self.reset()

    def reset(self) -> None:
        self.limbs = {side: Limb(self.stages[0], self._debounce_frames) for side in ("left", "right")}
        self._finished: Optional[Limb] = None

    def interrupt(self) -> None:
        for limb in self.limbs.values():
            limb.interrupt()

    @property
    def window_size(self) -> int:
        return self._debounce_frames

    @window_size.setter
    def window_size(self, frames: int) -> None:
        self._debounce_frames = frames
        for limb in self.limbs.values():
            limb.filter.trigger_frames = frames

    @property
    def active(self) -> Optional[Limb]:
        """The limb that is exercising: just back at rest, else away from rest, else the one that moved most."""
        if self._finished is not None:
            return self._finished
        seen = [limb for limb in self.limbs.values() if limb.angle is not None]
        moving = [limb for limb in seen if limb.phase != self.stages[0]]
        return self._furthest(moving or seen, key=lambda limb: limb.angle, default=None)

    def update(self, angles: Mapping[str, Optional[float]], place: Place,
               timestamp_sec: Optional[float] = None) -> int:
        """Process the angles of one frame; return the number of repetitions completed by it."""
        reps = 0
        self._finished = None
        for side, limb in self.limbs.items():
            limb.away += 1
            angle = angles.get(side)
            limb.angle = angle if angle is not None and math.isfinite(angle) else None
            limb.in_place.update(place)
            if limb.angle is None:
                limb.interrupt()
            elif self._advance(limb, limb.angle, timestamp_sec):
                self._finished = limb
                other = self.limbs["right" if side == "left" else "left"]
                if limb.same_rep:
                    limb.same_rep = False
                elif not limb.in_place.moved:
                    reps += 1
                    other.same_rep = other.phase == self.stages[3] or other.away > 0.55 * limb.away
        return reps

    def _advance(self, limb: Limb, angle: float, timestamp_sec: Optional[float]) -> bool:
        """Move the debounced stage of one limb; True when it returned to rest after a full movement."""
        rest, out, end, back = self.stages
        if limb.phase == rest:
            limb.min_angle = limb.max_angle = angle
            if limb.candidate is None:
                limb.in_place.begin()
        else:
            limb.min_angle = min(limb.min_angle, angle)
            limb.max_angle = max(limb.max_angle, angle)
        candidate = self._next_stage(limb.phase, angle, limb.max_angle)
        if candidate == limb.phase:
            limb.interrupt()
            if candidate == rest:
                limb.away = 0
            return False
        if candidate != limb.candidate:
            limb.interrupt()
            limb.candidate = candidate
        if not limb.filter.update(True, timestamp_sec=timestamp_sec):
            return False
        done = limb.phase == back and candidate == rest
        if candidate == out:
            limb.min_angle = limb.max_angle = angle
        if candidate in (out, end):
            limb.same_rep = False    # moving out again: a new repetition
        limb.phase = candidate
        limb.interrupt()
        return done


class FeedbackList(list):
    """Subclass of list with convenient substring membership testing."""

    def __contains__(self, item: Any) -> bool:
        if super().__contains__(item):
            return True
        if isinstance(item, str):
            return any(item in elem for elem in self if isinstance(elem, str))
        return False


@dataclass
class ExerciseResult:
    """Standard result structure returned by an exercise tracker per frame.

    Attributes:
        exercise_name: Canonical exercise identifier (e.g. "squat", "shoulder_abduction").
        reps: Completed repetition count.
        phase: Current movement phase / stage (e.g. "standing", "descent", "inflection", "ascent").
        current_rom_deg: Current joint angle / range of motion in degrees (or None if invalid).
        peak_rom_deg: Peak ROM achieved in current repetition / session in degrees (or None).
        status: High-level status: "NORMAL" | "COMPENSATION DETECTED" | "INVALID" | "UNKNOWN".
        valid: Whether sufficient valid keypoints are detected to perform kinematics analysis.
        score: Execution quality score [0.0..100.0] or None when valid=False.
        compensations: Dict mapping compensation name to detected flag (bool or None).
        metrics: Dict mapping metric name to quantified float value (or None).
        feedback: List of real-time guidance messages.
    """

    exercise_name: str
    reps: int
    phase: str
    current_rom_deg: Optional[float]
    peak_rom_deg: Optional[float]
    status: str
    valid: bool
    score: Optional[float]
    compensations: dict[str, Optional[bool]] = field(default_factory=dict)
    metrics: dict[str, Optional[float]] = field(default_factory=dict)
    feedback: list[str] = field(default_factory=list)

    # Backward compatibility properties
    @property
    def stage(self) -> str:
        return self.phase

    @property
    def count(self) -> int:
        return self.reps

    @property
    def current_angle(self) -> float:
        return self.current_rom_deg if self.current_rom_deg is not None else 0.0

    @property
    def min_angle(self) -> float:
        val = self.metrics.get("min_angle")
        return float(val) if val is not None else 0.0

    @property
    def max_angle(self) -> float:
        val = self.metrics.get("max_angle")
        return float(val) if val is not None else 0.0

    @property
    def rom_achieved(self) -> float:
        return self.peak_rom_deg if self.peak_rom_deg is not None else 0.0

    @property
    def form_score(self) -> float:
        return self.score if self.score is not None else 0.0

    @property
    def active_compensations(self) -> list[str]:
        return [k for k, v in self.compensations.items() if v is True]


class BaseExerciseTracker(ABC):
    """Abstract base class for all rehabilitation exercise trackers."""

    def __init__(self, exercise_name: str, debounce_frames: int = 1, min_conf: float = 0.4) -> None:
        self.exercise_name = exercise_name
        self.debounce_frames = max(1, int(debounce_frames))
        self.min_conf = float(min_conf)
        self.reps: int = 0
        self.phase: str = "initial"
        self.current_rom_deg: Optional[float] = None
        self.peak_rom_deg: Optional[float] = None
        self.status: str = "UNKNOWN"
        self.valid: bool = False
        self.score: Optional[float] = None
        self.compensations: dict[str, Optional[bool]] = {}
        self.metrics: dict[str, Optional[float]] = {}
        self.feedback: list[str] = FeedbackList()
        self._manual_active_comps: Optional[list[str]] = None

    @property
    def count(self) -> int:
        return self.reps

    @count.setter
    def count(self, val: int) -> None:
        self.reps = val

    @property
    def stage(self) -> str:
        return self.phase

    @stage.setter
    def stage(self, val: str) -> None:
        self.phase = val

    @property
    def current_angle(self) -> float:
        return self.current_rom_deg if self.current_rom_deg is not None else 0.0

    @current_angle.setter
    def current_angle(self, val: float) -> None:
        self.current_rom_deg = val

    @property
    def rom_achieved(self) -> float:
        return self.peak_rom_deg if self.peak_rom_deg is not None else 0.0

    @rom_achieved.setter
    def rom_achieved(self, val: float) -> None:
        self.peak_rom_deg = val

    @property
    def form_score(self) -> Optional[float]:
        return self.score

    @form_score.setter
    def form_score(self, val: Optional[float]) -> None:
        self.score = val

    @property
    def active_compensations(self) -> list[str]:
        if self._manual_active_comps is not None:
            return self._manual_active_comps
        return [k for k, v in self.compensations.items() if v is True]

    @active_compensations.setter
    def active_compensations(self, val: list[str]) -> None:
        self._manual_active_comps = list(val)
        for k in list(self.compensations.keys()):
            self.compensations[k] = (k in val)

    @abstractmethod
    def update(self, keypoints: Any, timestamp_sec: Optional[float] = None) -> ExerciseResult:
        """Process a single frame of keypoints and return the updated ExerciseResult.

        Must never crash or return NaN on missing, empty, or corrupted keypoints.
        """
        pass

    @abstractmethod
    def reset(self) -> None:
        """Reset internal counters, filters, and state machine."""
        pass

    def update_params(self, **kwargs: Any) -> None:
        """Dynamically update tracker parameters and debounce filter configurations."""
        alias_map = {
            "shrug_threshold": "shrug_threshold_deg",
            "trunk_lean_threshold": "trunk_lean_threshold_deg",
            "valgus_threshold": "valgus_threshold_deg",
            "asym_threshold": "asym_threshold_deg",
            "recline_threshold": "recline_threshold_deg",
            "target_extension": "target_extension_deg",
            "backward_lean_threshold": "backward_lean_threshold_deg",
        }

        resolved: dict[str, Any] = {}
        for k, v in kwargs.items():
            if v is None:
                continue
            canonical = alias_map.get(k, k)
            resolved[canonical] = v

        if "debounce_frames" in resolved:
            try:
                df = max(1, int(resolved["debounce_frames"]))
                self.debounce_frames = df
                for attr_name in dir(self):
                    if attr_name.startswith("__"):
                        continue
                    try:
                        attr = getattr(self, attr_name, None)
                    except Exception:
                        continue
                    if attr is not None and hasattr(attr, "window_size"):
                        attr.window_size = df
                    elif attr is not None and hasattr(attr, "trigger_frames") and hasattr(attr, "recovery_frames"):
                        attr.trigger_frames = df
                        attr.recovery_frames = df
            except (ValueError, TypeError):
                pass

        if "min_conf" in resolved:
            try:
                self.min_conf = max(0.0, min(1.0, float(resolved["min_conf"])))
            except (ValueError, TypeError):
                pass

        if "trunk_lean_threshold_deg" in resolved:
            try:
                v_val = float(resolved["trunk_lean_threshold_deg"])
                if hasattr(self, "trunk_lean_threshold_deg"):
                    self.trunk_lean_threshold_deg = v_val
                if hasattr(self, "backward_lean_threshold_deg"):
                    self.backward_lean_threshold_deg = v_val
                if hasattr(self, "recline_threshold_deg"):
                    self.recline_threshold_deg = v_val
            except (ValueError, TypeError):
                pass

        for k, v in resolved.items():
            if k in ("debounce_frames", "min_conf", "trunk_lean_threshold_deg"):
                continue
            if hasattr(self, k):
                try:
                    cur = getattr(self, k)
                    if isinstance(cur, float):
                        setattr(self, k, float(v))
                    elif isinstance(cur, int):
                        setattr(self, k, int(v))
                    else:
                        setattr(self, k, v)
                except (ValueError, TypeError):
                    setattr(self, k, v)


__all__ = [
    "BaseExerciseTracker",
    "ExerciseResult",
    "FeedbackList",
]
