"""Broadband imaging on an angular grid, using only the array and microphone data."""

from dataclasses import dataclass

import numpy as np

from .geometry import default_array, direction

METHODS = ("MUSIC", "MVDR", "SRP-PHAT")


def spectrum(samples, fs, low=4000, high=12000, nfft=960):
    """Return Hz and complex (frequency, frame, mic) snapshots, without overlap."""
    x = np.asarray(samples)
    if x.ndim != 2 or not np.isrealobj(x) or not np.isfinite(x).all() or not x.shape[1]:
        raise ValueError("Expected real, finite (time,microphone) samples")
    if not 0 < low <= high < fs / 2 or nfft < 4:
        raise ValueError("Band must lie strictly between DC and Nyquist")
    n = len(x) // nfft
    if n < 3:
        raise ValueError("Need at least three complete frames")
    f = np.fft.rfftfreq(nfft, 1 / fs)
    keep = (f >= low) & (f <= high)
    if not keep.any():
        raise ValueError("No Fourier bins in requested band")
    frames = x[: n * nfft].reshape(n, nfft, -1) * np.hanning(nfft)[None, :, None]
    return f[keep], np.fft.rfft(frames, axis=1)[:, keep].transpose(1, 0, 2).copy()


def normalize(rows):
    return rows / np.maximum(rows.max(axis=-1, keepdims=True), 1e-30)


@dataclass
class Result:
    angles: np.ndarray
    hz: np.ndarray
    maps: dict[str, np.ndarray]
    ranks: np.ndarray
    # Per-band images are retained only on request.
    bands: np.ndarray | None = None


class Wideband:
    def __init__(self, radius=1.5, speed=343.0, extent=45.0, step=0.5, array=None):
        self.array = default_array() if array is None else array
        if not 0 < step <= extent < 90 or not np.isclose(
            round(extent / step) * step, extent
        ):
            raise ValueError("Grid step must divide extent")
        if (
            not np.isfinite([radius, speed]).all()
            or speed <= 0
            or radius <= np.linalg.norm(self.array.xyz_m, axis=1).max()
        ):
            raise ValueError("Require a positive speed and a radius outside the array")
        self.radius = radius
        self.speed = speed
        self.angles = np.linspace(-extent, extent, 2 * round(extent / step) + 1)
        u = direction(*np.meshgrid(self.angles, self.angles)).reshape(-1, 3)
        d = self.array.distances(u * radius)
        self.phase = 2j * np.pi * (d - radius) / speed
        self.taper = (1 / d) / np.linalg.norm(1 / d, axis=1, keepdims=True)

    def maps(self, hz, x, group=1, source_count=2, loading=0.001, keep=False):
        """group=1: mean of normalized maps. Larger groups pool adjacent bins before imaging."""
        hz = np.asarray(hz, dtype=float)
        x = np.asarray(x, dtype=complex)
        m = len(self.array.names)
        if (
            hz.ndim != 1
            or not len(hz)
            or not np.isfinite(hz).all()
            or (hz <= 0).any()
            or (np.diff(hz) <= 0).any()
            or x.ndim != 3
            or x.shape[0] != len(hz)
            or x.shape[2] != m
            or not np.isfinite(x).all()
        ):
            raise ValueError(
                "Expected increasing frequencies and (frequency,frame,microphone) data"
            )
        if (
            not isinstance(group, int)
            or group < 1
            or (
                source_count is not None
                and (
                    not isinstance(source_count, int)
                    or not 1 <= source_count < min(m, x.shape[1])
                )
            )
            or not np.isfinite(loading)
            or loading <= 0
        ):
            raise ValueError("Invalid bin group, source count or diagonal loading")
        norms = np.max(abs(x), axis=(1, 2))
        if norms.max() == 0:
            raise ValueError("Silent input")
        # Exclude numerically empty bins before normalization.
        valid = norms > norms.max() * 1e-12
        hz = hz[valid]
        x = x[valid] / norms.max()
        csm = x.transpose(0, 2, 1) @ x.conj() / x.shape[1]
        ph = x / np.maximum(abs(x), 1e-15)
        phat = ph.transpose(0, 2, 1) @ ph.conj() / x.shape[1]
        groups = np.array_split(np.arange(len(hz)), int(np.ceil(len(hz) / group)))
        centers = np.array([hz[g].mean() for g in groups])
        size = len(self.angles)
        total = np.zeros((len(METHODS), size * size))
        ranks = []
        bands = [] if keep else None
        # Reuse the phase increment on uniform frequency grids.
        previous = None
        stride = None
        for center, g in zip(centers, groups):
            if previous is None:
                w = np.exp(self.phase * center)
            else:
                if stride != center - previous:
                    stride = center - previous
                    delta = np.exp(self.phase * stride)
                w *= delta
            previous = center
            c = csm[g].mean(axis=0)
            values, vectors = np.linalg.eigh(c)
            proj = abs((w * self.taper) @ vectors) ** 2
            rank = source_count
            if rank is None:
                # Strong spatial modes may include reflected paths, not just emitters.
                floor = np.median(values[: max(1, 3 * m // 8)])
                rank = int(np.clip(np.sum(values > 2.5 * floor), 1, m - 1))
            ranks.append(rank)
            music = 1 / np.maximum(proj[:, :-rank].sum(axis=1), 1e-14)
            mvdr = 1 / (proj @ (1 / (values.clip(min=0) + loading * values.mean())))
            srp = np.einsum("ij,ij->i", w @ phat[g].mean(axis=0), w.conj()).real.clip(
                min=0
            )
            part = normalize(np.stack((music, mvdr, srp)))
            total += len(g) * part
            if keep:
                bands.append(part.reshape(-1, size, size).astype(np.float32))
        maps = dict(zip(METHODS, normalize(total).reshape(-1, size, size), strict=True))
        return Result(
            self.angles,
            centers,
            maps,
            np.asarray(ranks),
            np.asarray(bands) if keep else None,
        )
