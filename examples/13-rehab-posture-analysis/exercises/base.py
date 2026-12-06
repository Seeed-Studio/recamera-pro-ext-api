"""Base classes and data contracts for rehabilitation exercise trackers."""
from __future__ import annotations

from abc import ABC, abstractmethod
from dataclasses import dataclass, field
from typing import Any, Dict, List, Optional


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
        feedback: List of real-time clinical guidance messages.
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
