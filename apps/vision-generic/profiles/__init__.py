"""Output profile registry covering security, fire/smoke, parking, and vb_default."""
from __future__ import annotations

from typing import Any, Callable

from .base import OutputProfile
from .esk_device import EskDeviceV1Profile
from .esk_hub import EskHubV1Profile
from .fire_smoke import FireSmokeV1Profile
from .parking import ParkingCountingV1Profile, ParkingSlotsV1Profile
from .vb_default import VbDefaultProfile

ProfileFactory = Callable[..., OutputProfile]

RESERVED_PROFILES: frozenset[str] = frozenset()

PROFILE_REGISTRY: dict[str, ProfileFactory] = {
    "fire_smoke_v1": FireSmokeV1Profile,
    "esk_hub_v1": EskHubV1Profile,
    "esk_device_v1": EskDeviceV1Profile,
    "edge_security_v1": EskHubV1Profile,
    "parking_counting_v1": ParkingCountingV1Profile,
    "parking_slots_v1": ParkingSlotsV1Profile,
    "vb_default": VbDefaultProfile,
}


def register_profile(name: str, factory: ProfileFactory) -> None:
    """Extension hook for registering custom output profiles."""
    if not name or not callable(factory):
        raise ValueError("profile name must be non-empty and factory must be callable")
    PROFILE_REGISTRY[name] = factory


def build_profile(name: str, **kwargs: Any) -> OutputProfile:
    if name in PROFILE_REGISTRY:
        return PROFILE_REGISTRY[name](**kwargs)
    raise ValueError(f"unknown output profile {name!r}")


__all__ = [
    "PROFILE_REGISTRY",
    "RESERVED_PROFILES",
    "OutputProfile",
    "build_profile",
    "register_profile",
]
