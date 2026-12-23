"""Output profile registry with explicit extension hook for Step 3 parking_* profiles."""
from __future__ import annotations

from typing import Any, Callable

from .base import OutputProfile
from .esk_device import EskDeviceV1Profile
from .esk_hub import EskHubV1Profile
from .fire_smoke import FireSmokeV1Profile
from .vb_default import VbDefaultProfile

ProfileFactory = Callable[..., OutputProfile]

RESERVED_PROFILES = frozenset(("parking_counting_v1", "parking_slots_v1"))

PROFILE_REGISTRY: dict[str, ProfileFactory] = {
    "fire_smoke_v1": FireSmokeV1Profile,
    "esk_hub_v1": EskHubV1Profile,
    "esk_device_v1": EskDeviceV1Profile,
    "vb_default": VbDefaultProfile,
}


def register_profile(name: str, factory: ProfileFactory) -> None:
    """Extension hook for adding Step 3 profiles (e.g. parking_counting_v1)."""
    if not name or not callable(factory):
        raise ValueError("profile name must be non-empty and factory must be callable")
    PROFILE_REGISTRY[name] = factory


def build_profile(name: str, **kwargs: Any) -> OutputProfile:
    if name in PROFILE_REGISTRY:
        return PROFILE_REGISTRY[name](**kwargs)
    if name in RESERVED_PROFILES:
        raise NotImplementedError(
            f"output profile {name!r} is reserved for Step 3 and not yet registered"
        )
    raise ValueError(f"unknown output profile {name!r}")


__all__ = [
    "PROFILE_REGISTRY",
    "RESERVED_PROFILES",
    "OutputProfile",
    "build_profile",
    "register_profile",
]
