"""16 Mic Array front view: +x right, +y up, +z toward the sound source. SI units."""

from dataclasses import dataclass
from itertools import combinations

import numpy as np

# USB capture order, one (microphone, x_mm, y_mm) row per channel.
MIC_POSITIONS_MM = (
    ("M01", 0.0, 17.5),
    ("M02", -14.36906, -15.68534),
    ("M03", 24.37568, 2.13925),
    ("M04", -21.66108, 16.60715),
    ("M05", 5.2, -29.39745),
    ("M06", 17.28814, 27.17757),
    ("M07", -33.22607, -8.93186),
    ("M08", 32.3645, -16.80889),
    ("M09", -13.18023, 36.0906),
    ("M10", -15.36919, -37.23289),
    ("M11", 38.09202, 17.82548),
    ("M12", -41.7549, 13.09688),
    ("M13", 22.7644, -39.28145),
    ("M14", 10.08839, 45.88818),
    ("M15", -39.68868, -27.90267),
    ("M16", 49.58541, -6.42553),
)


@dataclass(frozen=True)
class Array:
    names: tuple[str, ...]
    xyz_m: np.ndarray

    @property
    def pairs(self):
        """All unique zero-based channel pairs."""
        return np.array(list(combinations(range(len(self.names)), 2)))

    @property
    def baselines_m(self):
        i, j = self.pairs.T
        return np.linalg.norm(self.xyz_m[i] - self.xyz_m[j], axis=1)

    def distances(self, xyz_m):
        """Source coordinates (..., 3) -> distances (..., microphones)."""
        points = np.asarray(xyz_m, dtype=float)
        if points.shape[-1:] != (3,) or not np.isfinite(points).all():
            raise ValueError("Expected finite 3D coordinates in metres")
        return np.linalg.norm(points[..., None, :] - self.xyz_m, axis=-1)


def default_array() -> Array:
    """Convert the planar 16 Mic Array coordinates to metres."""
    names = tuple(name for name, _, _ in MIC_POSITIONS_MM)
    if names != tuple(f"M{i:02d}" for i in range(1, 17)):
        raise ValueError("Expected M01 through M16 in USB channel order")
    xyz = np.array([(x, y, 0.0) for _, x, y in MIC_POSITIONS_MM]) / 1000
    if not np.isfinite(xyz).all() or len(np.unique(xyz, axis=0)) != 16:
        raise ValueError("Invalid or duplicate microphone positions")
    xyz.flags.writeable = False
    return Array(names, xyz)


def direction(az_deg, el_deg):
    """Unit vector(s). Zero points down +z. Positive azimuth right, elevation up."""
    az, el = np.broadcast_arrays(np.deg2rad(az_deg), np.deg2rad(el_deg))
    return np.stack(
        (np.cos(el) * np.sin(az), np.sin(el), np.cos(el) * np.cos(az)), axis=-1
    )
