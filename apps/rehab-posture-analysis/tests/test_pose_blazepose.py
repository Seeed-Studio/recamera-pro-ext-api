"""MediaPipe Pose decoding, crop geometry and person selection, with synthetic model outputs."""
from __future__ import annotations

import math
import os
import sys
from types import SimpleNamespace

import numpy as np
import pytest

BASE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
# The app is in the parent directory, or in its rehab/ subdirectory.
HERE = BASE if os.path.exists(os.path.join(BASE, "app.py")) else os.path.join(BASE, "rehab")
if HERE not in sys.path:
    sys.path.insert(0, HERE)

import pose_blazepose as bp

W, H = 640, 480


def detector_outputs(people):
    """people: [(hip_x, hip_y, crop_size, score)] in frame pixels."""
    anchors = bp.ssd_anchors()
    boxes, logits = np.zeros((1, 2254, 12), np.float32), np.full((1, 2254, 1), -20.0, np.float32)
    side = max(W, H)
    for hip_x, hip_y, size, score in people:
        reach = size / (2 * bp.CROP_SCALE)
        pts = np.array([[hip_x, hip_y - reach / 2], [hip_x, hip_y], [hip_x, hip_y - reach]], np.float32)
        pts = (pts + [(side - W) / 2, (side - H) / 2]) / side
        i = int(np.argmin(np.hypot(*(anchors - pts[0]).T)))
        while logits[0, i, 0] > -20:
            i += 1
        offs = (pts - anchors[i]) * bp.DETECTOR_SIZE
        box = [offs[0][0], offs[0][1], size / side * 80, size / side * 80]
        boxes[0, i] = [*box, *offs[1], *offs[2], 0, 0, 0, 0]
        logits[0, i, 0] = math.log(score / (1 - score))
    return [boxes, logits]


def landmark_outputs(presence=0.99, radius=80.0):
    """A person centred in the crop; heatmap silent, so coordinates pass through."""
    raw = np.zeros((39, 5), np.float32)
    raw[:, :2] = 128
    raw[:, 3] = 5
    raw[0, :2] = (128, 30)
    raw[bp.BODY_CIRCLE, :2] = (128, 128 - radius)
    return [raw.reshape(1, 195), np.array([[presence]], np.float32), np.full((1, 64, 64, 39), -20, np.float32),
            np.tile(np.float32([0.1, 0.2, 0.3]), 39)[None]]


class Models:
    def __init__(self, people=()):
        self.present, self.presence, self.searches = list(people), 0.99, 0
        # crop size after one step = 2 * CROP_SCALE * radius px of the 256 px crop
        self.radius = bp.LANDMARK_SIZE / (2 * bp.CROP_SCALE)

    def detect(self, image):
        assert image.shape == (224, 224, 3) and image.dtype == np.uint8
        self.searches += 1
        return detector_outputs(self.present)

    def landmark(self, image):
        assert image.shape == (256, 256, 3) and image.dtype == np.uint8
        return landmark_outputs(self.presence, self.radius)


FRAME = SimpleNamespace(data=np.zeros((H, W, 3), np.uint8), w=W, h=H)


def test_anchor_layout():
    anchors = bp.ssd_anchors()
    assert anchors.shape == (2254, 2)
    np.testing.assert_allclose(anchors[[0, 1, 2]], [[.5 / 28, .5 / 28], [.5 / 28, .5 / 28], [1.5 / 28, .5 / 28]], atol=1e-6)
    np.testing.assert_allclose(anchors[-1], [6.5 / 7, 6.5 / 7], atol=1e-6)


def test_detection_maps_back_to_frame_pixels():
    crop, = bp.decode_detections(*detector_outputs([(200, 260, 300, 0.9)]), W, H)
    assert (crop.cx, crop.cy, crop.size) == pytest.approx((200, 260, 300), abs=0.1)
    assert crop.angle == pytest.approx(0, abs=1e-3)


def test_overlapping_detections_are_merged_and_low_scores_dropped():
    outputs = detector_outputs([(200, 260, 300, 0.9), (204, 260, 300, 0.9), (500, 260, 200, 0.3)])
    crop, = bp.decode_detections(*outputs, W, H)
    assert crop.cx == pytest.approx(202, abs=0.1)


def test_detector_runs_only_until_a_person_is_found():
    models = Models([(200, 260, 300, 0.9)])
    pose = bp.BlazePose(models.detect, models.landmark)
    people = [pose.people(FRAME, True) for _ in range(5)]
    assert models.searches == 1
    assert all(len(p) == 1 and len(p[0]["keypoints"]) == 33 for p in people)
    assert people[-1][0]["keypoints"][23][:2] == pytest.approx([200, 260], abs=0.5)


def test_nobody_keeps_searching():
    models = Models()
    pose = bp.BlazePose(models.detect, models.landmark)
    assert [pose.people(FRAME, False) for _ in range(4)] == [[]] * 4
    assert models.searches == 4


def test_new_session_takes_the_largest_person():
    models = Models([(120, 260, 180, 0.99), (450, 260, 320, 0.6)])
    person, = bp.BlazePose(models.detect, models.landmark).people(FRAME, False)
    assert person["keypoints"][23][0] == pytest.approx(450, abs=0.5)


def test_after_a_loss_only_the_same_place_is_accepted():
    models = Models([(150, 260, 240, 0.9)])
    pose = bp.BlazePose(models.detect, models.landmark)
    pose.people(FRAME, False)
    models.presence, models.present = 0.1, [(500, 260, 300, 0.9)]
    assert pose.people(FRAME, True) == []
    models.presence = 0.99
    assert pose.people(FRAME, True) == []          # bystander elsewhere, count still held
    models.present.append((160, 260, 240, 0.7))
    person, = pose.people(FRAME, True)             # subject is back
    assert person["keypoints"][23][0] == pytest.approx(160, abs=0.5)


def test_heatmap_moves_confident_points_only():
    xy = np.array([[0.5, 0.5], [0.5, 0.5], [1.2, 0.5]], np.float32)
    heat = np.full((64, 64, 3), -20.0, np.float32)
    heat[33, 34, 0] = heat[33, 34, 2] = 20
    out = bp.refine_with_heatmap(xy, heat)
    np.testing.assert_allclose(out, [[34 / 64, 33 / 64], [0.5, 0.5], [1.2, 0.5]], atol=1e-3)


def test_tilted_body_gives_a_rotated_crop():
    crop = bp._crop_from_points((100, 100), (150, 100))   # head points to the right of the image
    assert math.degrees(crop.angle) == pytest.approx(90)
    assert crop.size == pytest.approx(125)
