"""Modular Rehabilitation Exercise Analyzers and Trackers."""
from __future__ import annotations

from typing import Any, Dict, List, Type

from .base import BaseExerciseTracker, ExerciseResult
from .curl import BicepCurlTracker
from .knee_extension import SeatedKneeExtensionTracker
from .shoulder import ShoulderAbductionTracker
from .squat import SquatRehabTracker

EXERCISE_REGISTRY: Dict[str, Type[BaseExerciseTracker]] = {
    "squat": SquatRehabTracker,
    "sit_to_stand": SquatRehabTracker,
    "squats": SquatRehabTracker,
    "shoulder": ShoulderAbductionTracker,
    "shoulder_abduction": ShoulderAbductionTracker,
    "shoulder_elevation": ShoulderAbductionTracker,
    "curl": BicepCurlTracker,
    "bicep_curl": BicepCurlTracker,
    "elbow_flexion": BicepCurlTracker,
    "knee_extension": SeatedKneeExtensionTracker,
    "seated_knee_extension": SeatedKneeExtensionTracker,
    "knee_ext": SeatedKneeExtensionTracker,
}

PRIMARY_EXERCISES = [
    "squat",
    "shoulder_abduction",
    "bicep_curl",
    "seated_knee_extension",
]


def list_exercises() -> List[str]:
    """Return a list of canonical exercise identifiers available for tracking."""
    return list(PRIMARY_EXERCISES)


def get_exercise_tracker(name: str, **kwargs: Any) -> BaseExerciseTracker:
    """Factory function to instantiate an exercise tracker by name or alias.

    Args:
        name: Name or alias of the exercise (case-insensitive, e.g. "squat", "shoulder_abduction").
        **kwargs: Optional configuration parameters passed to the tracker constructor.

    Returns:
        Instantiated BaseExerciseTracker subclass.

    Raises:
        ValueError: If name is not recognized.
    """
    key = name.strip().lower().replace("-", "_").replace(" ", "_")
    tracker_cls = EXERCISE_REGISTRY.get(key)
    if tracker_cls is None:
        valid = ", ".join(f"'{k}'" for k in PRIMARY_EXERCISES)
        raise ValueError(f"Unknown exercise tracker: {name!r}. Supported exercises: [{valid}]")
    return tracker_cls(**kwargs)


__all__ = [
    "BaseExerciseTracker",
    "BicepCurlTracker",
    "ExerciseResult",
    "SeatedKneeExtensionTracker",
    "ShoulderAbductionTracker",
    "SquatRehabTracker",
    "get_exercise_tracker",
    "list_exercises",
]
