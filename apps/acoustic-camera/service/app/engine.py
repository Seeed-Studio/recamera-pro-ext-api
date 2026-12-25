"""96 kHz wideband MUSIC imaging on reCamera Pro."""

import math
from dataclasses import asdict, dataclass, replace

import numpy as np

from mic16.acoustics import Background, BandSpectrum
from mic16.geometry import direction
from mic16.wideband import Wideband

FS = 96000
SAMPLES = FS // 10
MAX_HZ = 40000
BIN_HZ = 50
NFFT = FS // BIN_HZ
N = 81


@dataclass(frozen=True)
class Settings:
    low: int = 4000
    high: int = 12000
    threshold: int = -100
    gate: int = 5
    denoise: bool = False

    def changed(self, patch):
        if not isinstance(patch, dict) or patch.keys() - asdict(self).keys():
            raise ValueError("无效参数")
        s = replace(self, **patch)
        if (
            any(type(x) is not int for x in [s.low, s.high, s.threshold, s.gate])
            or type(s.denoise) is not bool
            or not 500 <= s.low <= s.high - 500 <= MAX_HZ - 500
            or s.low % 100
            or s.high % 100
            or not -120 <= s.threshold <= 0
            or not 0 <= s.gate <= 20
        ):
            raise ValueError("参数超出范围")
        return s


def db(power):
    return 10 * np.log10(np.maximum(power, 1e-16))


def steering(phase, taper, hz):
    return (np.exp(phase * hz) * taper).astype(np.complex64)


def distance(w, vectors):
    # Project onto the signal subspace (at most two coherent directions).
    a = w @ vectors
    return np.maximum(1 - np.einsum("ij,ij->i", a, a.conj()).real, 1e-6)


class Engine:
    def __init__(self):
        self.grid = Wideband(radius=1.5, extent=80, step=2)
        self.win = np.hanning(NFFT)
        self.norm = 2 / (NFFT * (self.win @ self.win) * (SAMPLES // NFFT))
        self.hz = np.arange(0, MAX_HZ + 1, BIN_HZ)
        self.config = None
        self.cache = {}
        self.refine = np.arange(-2, 2.01, 0.5)

    def configure(self, s):
        if self.config is None or (s.low, s.high, s.denoise) != (
            self.config.low,
            self.config.high,
            self.config.denoise,
        ):
            self.bg = Background(20) if s.denoise else None
            self.band = slice(s.low // BIN_HZ, s.high // BIN_HZ + 1)
            self.freq = self.hz[self.band]
            self.groups = np.array_split(
                np.arange(len(self.freq)), math.ceil((s.high - s.low) / 2000)
            )
        self.config = s

    def warm(self, s):
        """Cache the starting scan before opening ALSA."""
        self.configure(s)
        for g in self.groups:
            hz = self.freq[g].mean()
            self.cache[hz] = steering(self.grid.phase, self.grid.taper, hz)

    def scan(self, bins):
        p = np.einsum("ftm,ftm->f", bins, bins.conj()).real
        if p.sum() <= 1e-24:
            return None
        k = int(p.argmax())
        main = np.arange(max(0, k - 1), min(len(p), k + 2))
        if p[main].sum() > 0.9 * p.sum():
            groups = [(main, self.freq[k])]
        else:
            # Limit worst-case scan work on ARM. RMS and spectrum still cover all bins.
            groups = [
                (g, self.freq[g].mean())
                for g in sorted(self.groups, key=lambda g: p[g].sum(), reverse=True)[:4]
            ]
        score = np.zeros(N * N)
        models = []
        for g, hz in groups:
            strength = p[g].sum()
            if strength < 1e-5 * p.sum():
                continue
            x = bins[g].reshape(-1, 16)
            values, vec = np.linalg.eigh(x.T @ x.conj())
            rank = (
                2
                if values[-2] > max(3 * np.median(values[:8]), 0.03 * values[-1])
                else 1
            )
            v = vec[:, -rank:].astype(np.complex64)
            if hz not in self.cache:
                if len(self.cache) >= 20:
                    self.cache.pop(next(iter(self.cache)))
                self.cache[hz] = steering(self.grid.phase, self.grid.taper, hz)
            delta = distance(self.cache[hz], v)
            weight = delta.min() * np.sqrt(strength)
            score += weight / delta
            models.append((hz, v, weight))
        score /= score.max()
        row, col = divmod(int(score.argmax()), N)
        az, el = self.grid.angles[[col, row]]
        contrast = float(-db(np.median(score)))
        if contrast >= self.config.gate:
            ax, ey = np.meshgrid(
                np.clip(az + self.refine, -80, 80), np.clip(el + self.refine, -80, 80)
            )
            d = self.grid.array.distances(
                self.grid.radius * direction(ax, ey).reshape(-1, 3)
            )
            phase = 2j * np.pi * (d - self.grid.radius) / self.grid.speed
            taper = (1 / d) / np.linalg.norm(1 / d, axis=1, keepdims=True)
            fine = sum(
                w / distance(steering(phase, taper, hz), v) for hz, v, w in models
            )
            idx = fine.argmax()
            az, el = ax.flat[idx], ey.flat[idx]
        return score, contrast, float(az), float(el)

    def process(self, raw, s):
        self.configure(s)
        # Five 20 ms Hann windows per 100 ms input block.
        x = np.frombuffer(raw, dtype="<i4").reshape(5, NFFT, 16)
        z = np.fft.rfft(x.transpose(0, 2, 1) * (self.win / 2**31), axis=-1)[
            :, :, : len(self.hz)
        ].transpose(2, 0, 1)
        power = np.sum(abs(z) ** 2, axis=(1, 2)) * (self.norm / 16)
        level = float(db(power[self.band].sum()))
        bins = z[self.band]
        spectrum = BandSpectrum(bins, self.freq, self.norm)
        learning = bool(self.bg and self.bg.remaining)
        if self.bg:
            bins = self.bg.apply(bins)
            spectrum.gain2 = self.bg.gain2
        result = {
            "level": round(level, 1),
            "contrast": 0,
            "settings": asdict(s),
            "peak": None,
            "learn": self.bg.remaining if self.bg else 0,
            "spectrum": np.clip(np.rint(db(power)), -160, 0).astype(int).tolist(),
        }
        if bins is None:
            result["state"] = "learn" if learning else "noise"
        elif level < s.threshold:
            result["state"] = "quiet"
        else:
            scan = self.scan(bins)
            result["state"] = "weak"
            if scan:
                score, contrast, az, el = scan
                result["contrast"] = round(contrast, 1)
                if contrast >= s.gate:
                    level, hz = spectrum.directional_peak(self.grid, az, el)
                    if hz and np.isfinite(level):
                        result.update(
                            state="active",
                            peak={"az": az, "el": el, "hz": hz, "db": round(level, 1)},
                        )
                        # Keep the median background dark even in low-contrast scenes.
                        span = round(min(20, max(1, contrast)), 1)
                        result["span"] = span
                        return result, np.clip(
                            np.rint((db(score) + span) * (255 / span)), 0, 255
                        ).astype("u1").tobytes()
        return result, b""
