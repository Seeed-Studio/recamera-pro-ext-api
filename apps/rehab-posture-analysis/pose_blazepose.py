"""MediaPipe Pose (BlazePose) as a two-stage pose source: person detector, then 33 landmarks.

Tensor layouts, SSD anchors, crop geometry and thresholds follow the public MediaPipe pose graphs
(Apache-2.0). The detector runs only while no person is being tracked; otherwise the crop for the next
frame comes from the landmarks of the current one.
"""
from __future__ import annotations

import math
from typing import Any, Callable, List, NamedTuple, Optional, Sequence

import cv2
import numpy as np

DETECTOR_SIZE = 224
LANDMARK_SIZE = 256
N_LANDMARKS = 33          # body landmarks; 33 and 34 below are crop alignment points
HIP_CENTER, BODY_CIRCLE = 33, 34
CROP_SCALE = 1.25
HEATMAP_KERNEL = 7
HEATMAP_MIN_CONF = 0.5


class Crop(NamedTuple):
    """Square crop in frame pixels; `angle` is the body tilt in radians, 0 = upright."""
    cx: float
    cy: float
    size: float
    angle: float


def _sigmoid(x):
    return 1.0 / (1.0 + np.exp(-np.clip(x, -80.0, 80.0)))


def ssd_anchors() -> np.ndarray:
    """Anchor centres in [0, 1]: two per cell on the 28 and 14 grids, six on the 7 grid."""
    rows = []
    for grid, per_cell in ((28, 2), (14, 2), (7, 6)):
        ys, xs = np.mgrid[0:grid, 0:grid]
        centres = np.stack([xs.ravel(), ys.ravel()], 1)
        rows.append(np.repeat((centres + 0.5) / grid, per_cell, axis=0))
    return np.concatenate(rows).astype(np.float32)


_ANCHORS = ssd_anchors()


def _crop_from_points(center, circle_point) -> Crop:
    dx, dy = circle_point[0] - center[0], circle_point[1] - center[1]
    return Crop(float(center[0]), float(center[1]), 2.0 * CROP_SCALE * math.hypot(dx, dy),
                math.atan2(dy, dx) + math.pi / 2)


def _overlap(a: np.ndarray, b: np.ndarray) -> float:
    w = min(a[2], b[2]) - max(a[0], b[0])
    h = min(a[3], b[3]) - max(a[1], b[1])
    if w <= 0 or h <= 0:
        return 0.0
    inter = w * h
    return inter / ((a[2] - a[0]) * (a[3] - a[1]) + (b[2] - b[0]) * (b[3] - b[1]) - inter)


def decode_detections(boxes: np.ndarray, logits: np.ndarray, frame_w: int, frame_h: int,
                      min_score: float = 0.5, iou: float = 0.3) -> List[Crop]:
    """Detector outputs for a letterboxed frame -> person crops, best score first."""
    scores = _sigmoid(np.asarray(logits, np.float32).reshape(-1))
    raw = np.asarray(boxes, np.float32).reshape(-1, 12)
    order = np.nonzero(scores >= min_score)[0]
    order = order[np.argsort(-scores[order])]
    points = raw[order].reshape(-1, 6, 2) / DETECTOR_SIZE
    half = points[:, 1] / 2
    points += _ANCHORS[order][:, None]          # every point except the size is anchor-relative
    rects = np.concatenate([points[:, 0] - half, points[:, 0] + half], 1)

    side = max(frame_w, frame_h)
    offset = np.array([(side - frame_w) / 2, (side - frame_h) / 2], np.float32)
    crops = []
    pending = list(range(len(order)))
    while pending:
        best = pending[0]
        group = [i for i in pending if _overlap(rects[best], rects[i]) > iou or i == best]
        pending = [i for i in pending if i not in group]
        # MediaPipe merges overlapping detections by score instead of dropping them.
        merged = np.average(points[group], axis=0, weights=scores[order[group]]) * side - offset
        crops.append(_crop_from_points(merged[2], merged[3]))
    return crops


def refine_with_heatmap(xy: np.ndarray, heatmap: np.ndarray) -> np.ndarray:
    """Move each point (in [0, 1]) to the local heatmap centroid when the heatmap is confident."""
    size = heatmap.shape[0]
    reach = np.arange(HEATMAP_KERNEL) - HEATMAP_KERNEL // 2
    inside = ((xy >= 0) & (xy < 1)).all(1)
    cells = np.where(inside[:, None], xy * size, 0).astype(np.int64)
    cols, rows = cells[:, :1] + reach, cells[:, 1:] + reach                      # (points, kernel)
    in_map = ((rows >= 0) & (rows < size))[:, :, None] & ((cols >= 0) & (cols < size))[:, None, :]
    window = heatmap[np.clip(rows, 0, size - 1)[:, :, None], np.clip(cols, 0, size - 1)[:, None, :],
                     np.arange(len(xy))[:, None, None]]
    weight = _sigmoid(window) * in_map
    confident = inside & (weight.max((1, 2)) >= HEATMAP_MIN_CONF)
    total = np.maximum(weight.sum((1, 2)), 1e-9)
    centroid = np.stack([(weight.sum(1) * cols).sum(1), (weight.sum(2) * rows).sum(1)], 1) / total[:, None] / size
    return np.where(confident[:, None], centroid, xy).astype(xy.dtype)


def _by_shape(outputs: Sequence[np.ndarray], size: int) -> np.ndarray:
    for out in outputs:
        out = np.asarray(out)
        if out.size == size:
            return out
    raise ValueError(f"no output with {size} values, got {[np.shape(o) for o in outputs]}")


class BlazePose:
    """Follow one person. `detect` and `landmark` take an RGB uint8 image and return raw model outputs."""

    model_frame = "cpu"  # the rotated crop needs full-resolution pixels in frame.data

    def __init__(self, detect: Callable[[np.ndarray], Any], landmark: Callable[[np.ndarray], Any],
                 min_detection: float = 0.5, min_presence: float = 0.5) -> None:
        self._detect = detect
        self._landmark = landmark
        self.min_detection = min_detection
        self.min_presence = min_presence
        self._crop: Optional[Crop] = None   # where the tracked person is; None = search
        self._last: Optional[Crop] = None   # where the person was last seen

    def people(self, frame: Any, same_person: bool) -> List[dict]:
        """Return the followed person as a 0/1-item list of {box, score, keypoints, world}.

        `keypoints` are [x, y, confidence] in frame pixels. `world` are [x, y, z] in metres from the hip centre,
        along the camera axes: x right, y down, z away from the camera.

        `same_person`: a count is in progress, so after a loss accept only somebody standing where the
        person was last seen. Otherwise take the person who looks largest.
        """
        rgb = frame.data
        crop = self._crop or self._search(rgb, self._last if same_person else None)
        self._crop = None
        if crop is None:
            return []
        points, world, presence, next_crop = self._landmarks(rgb, crop)
        if presence < self.min_presence:
            return []
        self._crop = self._last = next_crop
        low, high = points[:, :2].min(0), points[:, :2].max(0)
        return [{"box": [*low.tolist(), *high.tolist()], "score": presence, "keypoints": points.tolist(),
                 "world": world.tolist()}]

    def _search(self, rgb: np.ndarray, near: Optional[Crop]) -> Optional[Crop]:
        h, w = rgb.shape[:2]
        scale = DETECTOR_SIZE / max(h, w)
        matrix = np.float32([[scale, 0, (DETECTOR_SIZE - w * scale) / 2],
                             [0, scale, (DETECTOR_SIZE - h * scale) / 2]])
        image = cv2.warpAffine(rgb, matrix, (DETECTOR_SIZE, DETECTOR_SIZE), flags=cv2.INTER_AREA)
        outputs = self._detect(image)
        n = len(_ANCHORS)
        crops = decode_detections(_by_shape(outputs, n * 12), _by_shape(outputs, n), w, h, self.min_detection)
        if near is not None:
            crops = [c for c in crops if math.hypot(c.cx - near.cx, c.cy - near.cy) < near.size / 4]
        return max(crops, key=lambda c: c.size, default=None)

    def _landmarks(self, rgb: np.ndarray, crop: Crop):
        cos, sin = math.cos(crop.angle), math.sin(crop.angle)
        k, half = crop.size / LANDMARK_SIZE, crop.size / 2
        matrix = np.float32([[cos * k, -sin * k, crop.cx - (cos - sin) * half],
                             [sin * k, cos * k, crop.cy - (sin + cos) * half]])
        image = cv2.warpAffine(rgb, matrix, (LANDMARK_SIZE, LANDMARK_SIZE),
                               flags=cv2.INTER_LINEAR | cv2.WARP_INVERSE_MAP)
        outputs = self._landmark(image)
        raw = _by_shape(outputs, 39 * 5).reshape(39, 5).astype(np.float32)
        heatmap = _by_shape(outputs, 64 * 64 * 39).reshape(64, 64, 39)
        presence = float(_by_shape(outputs, 1).reshape(-1)[0])
        xy = refine_with_heatmap(raw[:, :2] / LANDMARK_SIZE, heatmap) * LANDMARK_SIZE
        xy = xy @ matrix[:, :2].T + matrix[:, 2]
        points = np.column_stack([xy, _sigmoid(raw[:, 3])])
        world = _by_shape(outputs, 39 * 3).reshape(39, 3).astype(np.float32)
        world[:, :2] = world[:, :2] @ np.float32([[cos, sin], [-sin, cos]])   # undo the crop rotation
        return points[:N_LANDMARKS], world[:N_LANDMARKS], presence, _crop_from_points(xy[HIP_CENTER], xy[BODY_CIRCLE])
