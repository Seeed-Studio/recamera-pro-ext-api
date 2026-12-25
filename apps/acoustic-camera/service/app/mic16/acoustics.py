"""Band-limited directional RMS and a common spectral mask for the 16 Mic Array."""

from dataclasses import dataclass

import numpy as np

from .geometry import direction
from .wideband import Wideband


@dataclass
class BandSpectrum:
    """One analysis window, stored with its map until video time matching."""

    bins: np.ndarray  # frequency x time x microphone, before denoising
    hz: np.ndarray
    norm: float  # single-sided FFT power to time-domain mean square

    gain2: np.ndarray | None = None

    def directional_dbfs(self, grid: Wideband, az, el):
        return self.directional_peak(grid, az, el)[0]

    def directional_peak(self, grid: Wideband, az, el):
        """Delay-and-sum at the projected peak, unity gain for phase-aligned signals."""
        distance = grid.array.distances(grid.radius * direction(az, el))
        delay = (distance - grid.radius) / grid.speed
        phase = np.exp(2j * np.pi * self.hz[:, None] * delay)
        aligned = np.einsum("ftm,fm->ft", self.bins, phase) / self.bins.shape[-1]
        by_frequency = self.norm * np.sum(np.abs(aligned) ** 2, axis=1)
        power = by_frequency.sum()
        dbfs = float(10 * np.log10(power)) if power > 0 else -np.inf
        # Keep RMS unmodified. Locate the strongest bin of the imaged signal.
        if self.gain2 is not None:
            by_frequency = by_frequency * self.gain2
        k = int(by_frequency.argmax())
        return dbfs, int(self.hz[k]) if by_frequency[k] > 0 else None


class Background:
    """Estimate stationary power per bin. Use identical gain on all 16 channels."""

    def __init__(self, count=20):
        self.count = count
        self.history = []
        self.floor = None
        self.gain2 = None

    @property
    def remaining(self):
        return self.count - len(self.history) if self.floor is None else 0

    def apply(self, bins):
        # Smooth 150 Hz of the noise estimate, without mixing complex phases.
        power = np.mean(np.abs(bins) ** 2, axis=(1, 2))
        smoothed = np.convolve(
            np.pad(power, 1, mode="edge"), [0.25, 0.5, 0.25], mode="valid"
        )
        if self.floor is None:
            self.history.append(smoothed)
            if len(self.history) == self.count:
                self.floor = np.median(self.history, axis=0)
                self.history.clear()
            return None
        # Only adapt to low-level frames. Don't learn a sustained foreground tone.
        rate = np.where(
            smoothed < self.floor, 0.04, np.where(smoothed < 1.8 * self.floor, 0.02, 0)
        )
        self.floor += rate * (smoothed - self.floor)
        gain2 = np.clip(1 - 1.8 * self.floor / np.maximum(smoothed, 1e-30), 0, 1)
        # A normalized MUSIC spectrum could otherwise magnify tiny fluctuations.
        if np.dot(gain2, power) <= 0.03 * power.sum():
            return None
        self.gain2 = gain2
        return bins * np.sqrt(gain2[:, None, None])
