"""Pin the pose keypoint decode to the Ultralytics definition and verify contract robustness.

Ultralytics ``Pose.kpts_decode`` computes ``(raw * 2 + (anchors - 0.5)) *
stride`` with ``anchors = grid + 0.5``, and the box decode measures DFL
distances from the same anchor. A raw keypoint offset of 0.25 therefore
lands exactly on the anchor centre, which is also the centre of a box with
equal left/right and top/bottom distances.
"""
from __future__ import annotations

import numpy as np
import pytest

from kit.runtime.postprocess.pose import (
    ContractError,
    N_KPT,
    _decode_pose,
    postprocess,
)
from kit.runtime.preprocess import LetterboxInfo

GRID = 20
STRIDE = 640 // GRID
COL, ROW = 7, 11


def _create_standard_outputs(n_kpt: int = 17) -> list[np.ndarray]:
    """Create 9 NCHW tensors with one person detected on the 20x20 stride-32 level."""
    kpt_ch = n_kpt * 3
    # Scale 80x80 (stride 8) - silent
    b80 = np.full((1, 64, 80, 80), -20.0, dtype=np.float32)
    c80 = np.full((1, 1, 80, 80), -20.0, dtype=np.float32)
    k80 = np.zeros((1, kpt_ch, 80, 80), dtype=np.float32)

    # Scale 40x40 (stride 16) - silent
    b40 = np.full((1, 64, 40, 40), -20.0, dtype=np.float32)
    c40 = np.full((1, 1, 40, 40), -20.0, dtype=np.float32)
    k40 = np.zeros((1, kpt_ch, 40, 40), dtype=np.float32)

    # Scale 20x20 (stride 32) - active detection at ROW, COL
    b20 = np.full((1, 64, 20, 20), -20.0, dtype=np.float32)
    for side in range(4):
        b20[0, side * 16 + 2, ROW, COL] = 20.0  # every side = 2 cells
    c20 = np.full((1, 1, 20, 20), -20.0, dtype=np.float32)
    c20[0, 0, ROW, COL] = 20.0
    k20 = np.zeros((1, kpt_ch, 20, 20), dtype=np.float32)
    k20[0, 0::3, ROW, COL] = 0.25
    k20[0, 1::3, ROW, COL] = 0.25
    k20[0, 2::3, ROW, COL] = 20.0

    return [b80, c80, k80, b40, c40, k40, b20, c20, k20]


def test_keypoint_offset_quarter_lands_on_anchor_centre():
    """Preserve standard Ultralytics 17-kpt anchor center verification."""
    xyxy, scores, kpts = _decode_pose(_create_standard_outputs(17), conf_thres=0.5)
    assert scores.shape == (1,)
    centre = ((COL + 0.5) * STRIDE, (ROW + 0.5) * STRIDE)
    box_centre = ((xyxy[0, 0] + xyxy[0, 2]) / 2, (xyxy[0, 1] + xyxy[0, 3]) / 2)
    np.testing.assert_allclose(box_centre, centre, atol=1e-3)
    np.testing.assert_allclose(kpts[0, :, 0], centre[0], atol=1e-3)
    np.testing.assert_allclose(kpts[0, :, 1], centre[1], atol=1e-3)


@pytest.mark.parametrize("n_kpt", [17, 33])
def test_multiscale_asymmetric_points_geometry(n_kpt: int):
    """Verify known non-symmetric geometry decoding across 80x80, 40x40, and 20x20 scales."""
    kpt_ch = n_kpt * 3
    input_size = 640

    # 1. Stride 8 (80x80): Person at row 10, col 20
    b80 = np.full((1, 64, 80, 80), -20.0, dtype=np.float32)
    c80 = np.full((1, 1, 80, 80), -20.0, dtype=np.float32)
    k80 = np.zeros((1, kpt_ch, 80, 80), dtype=np.float32)
    # Box: left=1 cell, top=2 cells, right=3 cells, bottom=4 cells
    r80, c80_col = 10, 20
    c80[0, 0, r80, c80_col] = 10.0  # high confidence
    b80[0, 0 * 16 + 1, r80, c80_col] = 20.0  # l = 1
    b80[0, 1 * 16 + 2, r80, c80_col] = 20.0  # t = 2
    b80[0, 2 * 16 + 3, r80, c80_col] = 20.0  # r = 3
    b80[0, 3 * 16 + 4, r80, c80_col] = 20.0  # b = 4
    for j in range(n_kpt):
        k80[0, j * 3 + 0, r80, c80_col] = 0.1 * (j + 1)
        k80[0, j * 3 + 1, r80, c80_col] = -0.05 * (j + 1)
        k80[0, j * 3 + 2, r80, c80_col] = 4.0

    # 2. Stride 16 (40x40): Person at row 25, col 15
    b40 = np.full((1, 64, 40, 40), -20.0, dtype=np.float32)
    c40 = np.full((1, 1, 40, 40), -20.0, dtype=np.float32)
    k40 = np.zeros((1, kpt_ch, 40, 40), dtype=np.float32)
    # Box: left=3 cells, top=1 cell, right=4 cells, bottom=2 cells
    r40, c40_col = 25, 15
    c40[0, 0, r40, c40_col] = 12.0
    b40[0, 0 * 16 + 3, r40, c40_col] = 20.0  # l = 3
    b40[0, 1 * 16 + 1, r40, c40_col] = 20.0  # t = 1
    b40[0, 2 * 16 + 4, r40, c40_col] = 20.0  # r = 4
    b40[0, 3 * 16 + 2, r40, c40_col] = 20.0  # b = 2
    for j in range(n_kpt):
        k40[0, j * 3 + 0, r40, c40_col] = -0.08 * (j + 1)
        k40[0, j * 3 + 1, r40, c40_col] = 0.12 * (j + 1)
        k40[0, j * 3 + 2, r40, c40_col] = 3.0

    # 3. Stride 32 (20x20): Person at row 5, col 12
    b20 = np.full((1, 64, 20, 20), -20.0, dtype=np.float32)
    c20 = np.full((1, 1, 20, 20), -20.0, dtype=np.float32)
    k20 = np.zeros((1, kpt_ch, 20, 20), dtype=np.float32)
    # Box: left=2 cells, top=3 cells, right=1 cell, bottom=5 cells
    r20, c20_col = 5, 12
    c20[0, 0, r20, c20_col] = 8.0
    b20[0, 0 * 16 + 2, r20, c20_col] = 20.0  # l = 2
    b20[0, 1 * 16 + 3, r20, c20_col] = 20.0  # t = 3
    b20[0, 2 * 16 + 1, r20, c20_col] = 20.0  # r = 1
    b20[0, 3 * 16 + 5, r20, c20_col] = 20.0  # b = 5
    for j in range(n_kpt):
        k20[0, j * 3 + 0, r20, c20_col] = 0.15 * (j + 1)
        k20[0, j * 3 + 1, r20, c20_col] = 0.22 * (j + 1)
        k20[0, j * 3 + 2, r20, c20_col] = 5.0

    outputs = [b80, c80, k80, b40, c40, k40, b20, c20, k20]
    xyxy, scores, kpts = _decode_pose(outputs, conf_thres=0.5, input_size=input_size)

    # 3 persons detected, ordered by spatial scale (80, 40, 20)
    assert len(scores) == 3
    assert kpts.shape == (3, n_kpt, 3)

    # Stride 8 checks (index 0)
    expected_box_80 = [
        (c80_col + 0.5 - 1.0) * 8,  # (20 + 0.5 - 1) * 8 = 156.0
        (r80 + 0.5 - 2.0) * 8,      # (10 + 0.5 - 2) * 8 = 68.0
        (c80_col + 0.5 + 3.0) * 8,  # (20 + 0.5 + 3) * 8 = 188.0
        (r80 + 0.5 + 4.0) * 8,      # (10 + 0.5 + 4) * 8 = 116.0
    ]
    np.testing.assert_allclose(xyxy[0], expected_box_80, atol=1e-3)
    for j in range(n_kpt):
        exp_kx = (0.1 * (j + 1) * 2.0 + c80_col) * 8
        exp_ky = (-0.05 * (j + 1) * 2.0 + r80) * 8
        exp_kc = 1.0 / (1.0 + np.exp(-4.0))
        np.testing.assert_allclose(kpts[0, j, 0], exp_kx, atol=1e-3)
        np.testing.assert_allclose(kpts[0, j, 1], exp_ky, atol=1e-3)
        np.testing.assert_allclose(kpts[0, j, 2], exp_kc, atol=1e-4)

    # Stride 16 checks (index 1)
    expected_box_40 = [
        (c40_col + 0.5 - 3.0) * 16,
        (r40 + 0.5 - 1.0) * 16,
        (c40_col + 0.5 + 4.0) * 16,
        (r40 + 0.5 + 2.0) * 16,
    ]
    np.testing.assert_allclose(xyxy[1], expected_box_40, atol=1e-3)
    for j in range(n_kpt):
        exp_kx = (-0.08 * (j + 1) * 2.0 + c40_col) * 16
        exp_ky = (0.12 * (j + 1) * 2.0 + r40) * 16
        exp_kc = 1.0 / (1.0 + np.exp(-3.0))
        np.testing.assert_allclose(kpts[1, j, 0], exp_kx, atol=1e-3)
        np.testing.assert_allclose(kpts[1, j, 1], exp_ky, atol=1e-3)
        np.testing.assert_allclose(kpts[1, j, 2], exp_kc, atol=1e-4)

    # Stride 32 checks (index 2)
    expected_box_20 = [
        (c20_col + 0.5 - 2.0) * 32,
        (r20 + 0.5 - 3.0) * 32,
        (c20_col + 0.5 + 1.0) * 32,
        (r20 + 0.5 + 5.0) * 32,
    ]
    np.testing.assert_allclose(xyxy[2], expected_box_20, atol=1e-3)
    for j in range(n_kpt):
        exp_kx = (0.15 * (j + 1) * 2.0 + c20_col) * 32
        exp_ky = (0.22 * (j + 1) * 2.0 + r20) * 32
        exp_kc = 1.0 / (1.0 + np.exp(-5.0))
        np.testing.assert_allclose(kpts[2, j, 0], exp_kx, atol=1e-3)
        np.testing.assert_allclose(kpts[2, j, 1], exp_ky, atol=1e-3)
        np.testing.assert_allclose(kpts[2, j, 2], exp_kc, atol=1e-4)


def test_shuffled_tensors_invariance():
    """Verify that arbitrarily shuffling the 9 tensors produces identical decoding output."""
    outputs = _create_standard_outputs(n_kpt=17)
    base_xyxy, base_scores, base_kpts = _decode_pose(outputs, conf_thres=0.5)

    rng = np.random.default_rng(2026)
    for _ in range(10):
        perm = rng.permutation(9)
        shuffled = [outputs[idx] for idx in perm]
        s_xyxy, s_scores, s_kpts = _decode_pose(shuffled, conf_thres=0.5)
        np.testing.assert_allclose(s_xyxy, base_xyxy, atol=1e-5)
        np.testing.assert_allclose(s_scores, base_scores, atol=1e-5)
        np.testing.assert_allclose(s_kpts, base_kpts, atol=1e-5)


def test_abnormal_tensors_rejected():
    """Verify that any non-conforming tensor schema raises ContractError."""
    valid_outputs = _create_standard_outputs(17)

    # 1. Output count != 9
    with pytest.raises(ContractError):
        _decode_pose([], conf_thres=0.5)
    with pytest.raises(ContractError):
        _decode_pose(valid_outputs[:3], conf_thres=0.5)
    with pytest.raises(ContractError):
        _decode_pose(valid_outputs[:8], conf_thres=0.5)
    with pytest.raises(ContractError):
        _decode_pose(valid_outputs + [valid_outputs[0]], conf_thres=0.5)

    # 2. Duplicate head / missing head within a scale (e.g. 2 box branches, 0 cls)
    dup_box_outs = list(valid_outputs)
    # replace 80x80 cls (index 1) with another 80x80 box
    dup_box_outs[1] = np.zeros((1, 64, 80, 80), dtype=np.float32)
    with pytest.raises(ContractError):
        _decode_pose(dup_box_outs, conf_thres=0.5)

    # 3. Missing kpt branch (e.g. replaced with an extra cls branch)
    missing_kpt_outs = list(valid_outputs)
    missing_kpt_outs[2] = np.zeros((1, 1, 80, 80), dtype=np.float32)
    with pytest.raises(ContractError):
        _decode_pose(missing_kpt_outs, conf_thres=0.5)

    # 4. Keypoint channels not in whitelist {51, 99}
    for invalid_ch in [48, 54, 60, 96, 102]:
        inv_kpt_outs = [
            np.zeros((1, 64, 80, 80), dtype=np.float32),
            np.zeros((1, 1, 80, 80), dtype=np.float32),
            np.zeros((1, invalid_ch, 80, 80), dtype=np.float32),
            np.zeros((1, 64, 40, 40), dtype=np.float32),
            np.zeros((1, 1, 40, 40), dtype=np.float32),
            np.zeros((1, invalid_ch, 40, 40), dtype=np.float32),
            np.zeros((1, 64, 20, 20), dtype=np.float32),
            np.zeros((1, 1, 20, 20), dtype=np.float32),
            np.zeros((1, invalid_ch, 20, 20), dtype=np.float32),
        ]
        with pytest.raises(ContractError):
            _decode_pose(inv_kpt_outs, conf_thres=0.5)

    # 5. Inconsistent keypoint channels across scales (e.g. 80x80 has 51, 40x40 has 99)
    mixed_scale_outs = list(valid_outputs)
    # replace 40x40 kpt branch with 99-ch tensor
    mixed_scale_outs[5] = np.zeros((1, 99, 40, 40), dtype=np.float32)
    with pytest.raises(ContractError):
        _decode_pose(mixed_scale_outs, conf_thres=0.5)

    # 6. Non-square spatial shape
    nonsquare_outs = list(valid_outputs)
    nonsquare_outs[0] = np.zeros((1, 64, 80, 40), dtype=np.float32)
    with pytest.raises(ContractError):
        _decode_pose(nonsquare_outs, conf_thres=0.5)

    # 7. Non-4D tensor
    non_4d_outs = list(valid_outputs)
    non_4d_outs[0] = np.zeros((64, 80, 80), dtype=np.float32)
    with pytest.raises(ContractError):
        _decode_pose(non_4d_outs, conf_thres=0.5)

    # 8. input_size not divisible by feature map
    with pytest.raises(ContractError):
        _decode_pose(valid_outputs, conf_thres=0.5, input_size=630)

    # 9. Non-1 batch size
    batch2_outs = list(valid_outputs)
    batch2_outs[0] = np.zeros((2, 64, 80, 80), dtype=np.float32)
    with pytest.raises(ContractError):
        _decode_pose(batch2_outs, conf_thres=0.5)

    # 10. Strides not {8, 16, 32} (e.g. input_size=320 -> strides {4, 8, 16})
    with pytest.raises(ContractError):
        _decode_pose(valid_outputs, conf_thres=0.5, input_size=320)


def test_keypoint_confidence_sigmoid_values():
    """Verify that keypoint confidence scores match exact sigmoid mathematical values."""
    outputs = _create_standard_outputs(n_kpt=17)
    # Logits: -5.0, -ln(3), 0, ln(3), 5.0
    logits = [-5.0, -1.0986122886681098, 0.0, 1.0986122886681098, 5.0]
    expected_probs = [1.0 / (1.0 + np.exp(-x)) for x in logits]

    k20 = outputs[8]  # 20x20 kpt branch
    for j, val in enumerate(logits):
        k20[0, j * 3 + 2, ROW, COL] = val

    xyxy, scores, kpts = _decode_pose(outputs, conf_thres=0.5)
    assert len(scores) == 1
    np.testing.assert_allclose(kpts[0, :len(logits), 2], expected_probs, atol=1e-5)


def test_postprocess_letterbox_coordinate_inversion():
    """Verify mathematical exactness of postprocess un-letterboxing and kpt_count reporting."""
    outputs = _create_standard_outputs(n_kpt=17)

    # Case 1: Widescreen original (1280x720) letterboxed into 640x640:
    # scale = 0.5, pad_w = 0, pad_h = 140
    info_wide = LetterboxInfo(scale=0.5, pad_w=0.0, pad_h=140.0, orig_w=1280, orig_h=720)
    res_wide = postprocess(outputs, info_wide, conf_thres=0.5)
    assert len(res_wide) == 1
    person = res_wide[0]

    assert person["kpt_count"] == 17
    assert len(person["keypoints"]) == 17

    # In letterbox space:
    # Anchor centre = ((7 + 0.5) * 32, (11 + 0.5) * 32) = (240.0, 368.0)
    # Box side is 2 cells = 64 px each side:
    # lx1 = 240 - 64 = 176, ly1 = 368 - 64 = 304
    # lx2 = 240 + 64 = 304, ly2 = 368 + 64 = 432
    # Un-letterboxed:
    # ox1 = (176 - 0) / 0.5 = 352.0
    # oy1 = (304 - 140) / 0.5 = 328.0
    # ox2 = (304 - 0) / 0.5 = 608.0
    # oy2 = (432 - 140) / 0.5 = 584.0
    np.testing.assert_allclose(person["box"], [352.0, 328.0, 608.0, 584.0], atol=0.2)

    # Keypoint was offset by raw 0.25 -> exactly on anchor centre (240.0, 368.0)
    # okx = (240 - 0) / 0.5 = 480.0
    # oky = (368 - 140) / 0.5 = 456.0
    for kp in person["keypoints"]:
        assert abs(kp[0] - 480.0) <= 0.2
        assert abs(kp[1] - 456.0) <= 0.2
        assert kp[2] > 0.99

    # Case 2: Portrait original (720x1280) letterboxed into 640x640:
    # scale = 0.5, pad_w = 140, pad_h = 0
    info_port = LetterboxInfo(scale=0.5, pad_w=140.0, pad_h=0.0, orig_w=720, orig_h=1280)
    res_port = postprocess(outputs, info_port, conf_thres=0.5)
    assert len(res_port) == 1
    p_port = res_port[0]

    assert p_port["kpt_count"] == 17
    # ox1 = (176 - 140) / 0.5 = 72.0
    # oy1 = (304 - 0) / 0.5 = 608.0
    # ox2 = (304 - 140) / 0.5 = 328.0
    # oy2 = (432 - 0) / 0.5 = 864.0
    np.testing.assert_allclose(p_port["box"], [72.0, 608.0, 328.0, 864.0], atol=0.2)
    # okx = (240 - 140) / 0.5 = 200.0
    # oky = (368 - 0) / 0.5 = 736.0
    for kp in p_port["keypoints"]:
        assert abs(kp[0] - 200.0) <= 0.2
        assert abs(kp[1] - 736.0) <= 0.2


def test_postprocess_n_kpt_mismatch_interception():
    """Verify that postprocess intercepts keypoint mismatches with ContractError."""
    outs_33 = _create_standard_outputs(n_kpt=33)

    # Calling postprocess with n_kpt=17 on 33-kpt model output must raise ContractError
    with pytest.raises(ContractError):
        postprocess(outs_33, None, conf_thres=0.5, n_kpt=17)

    # Calling postprocess with invalid/unsupported n_kpt must raise ContractError
    with pytest.raises(ContractError):
        postprocess(outs_33, None, conf_thres=0.5, n_kpt=21)

    outs_17 = _create_standard_outputs(n_kpt=17)
    # Calling postprocess with n_kpt=33 on 17-kpt model output must raise ContractError
    with pytest.raises(ContractError):
        postprocess(outs_17, None, conf_thres=0.5, n_kpt=33)


def test_postprocess_33_keypoints_full_output():
    """Verify complete postprocess output for 33-kpt BlazePose model including kpt_count == 33."""
    outputs_33 = _create_standard_outputs(n_kpt=33)

    # Case 1: un-letterboxing with LetterboxInfo, explicit n_kpt=33
    info_wide = LetterboxInfo(scale=0.5, pad_w=0.0, pad_h=140.0, orig_w=1280, orig_h=720)
    res_wide = postprocess(outputs_33, info_wide, conf_thres=0.5, n_kpt=33)
    assert len(res_wide) == 1
    person = res_wide[0]

    assert person["kpt_count"] == 33
    assert len(person["keypoints"]) == 33
    np.testing.assert_allclose(person["box"], [352.0, 328.0, 608.0, 584.0], atol=0.2)
    assert person["score"] > 0.9

    for kp in person["keypoints"]:
        assert len(kp) == 3
        assert abs(kp[0] - 480.0) <= 0.2
        assert abs(kp[1] - 456.0) <= 0.2
        assert kp[2] > 0.99

    # Case 2: default n_kpt=None automatically resolves to 33 keypoints
    res_default = postprocess(outputs_33, info_wide, conf_thres=0.5)
    assert len(res_default) == 1
    assert res_default[0]["kpt_count"] == 33
    assert len(res_default[0]["keypoints"]) == 33


def test_postprocess_fused_head_33kpt_contract():
    """Verify single fused tensor [1, 104, 8400] output decoding and un-letterboxing."""
    fused = np.zeros((1, 104, 8400), dtype=np.float32)
    # Put an active person detection at anchor 0
    # Box: cx=320, cy=240, w=100, h=200
    fused[0, 0, 0] = 320.0
    fused[0, 1, 0] = 240.0
    fused[0, 2, 0] = 100.0
    fused[0, 3, 0] = 200.0
    fused[0, 4, 0] = 0.95  # Score

    # 33 keypoints
    for j in range(33):
        fused[0, 5 + j * 3, 0] = 310.0 + j * 2.0  # x
        fused[0, 6 + j * 3, 0] = 230.0 + j * 1.5  # y
        fused[0, 7 + j * 3, 0] = 0.88             # conf

    # Test mode with 1 tensor
    res = postprocess([fused], None, conf_thres=0.5, n_kpt=33)
    assert len(res) == 1
    det = res[0]
    assert det["kpt_count"] == 33
    assert len(det["keypoints"]) == 33
    assert det["score"] == pytest.approx(0.95, abs=1e-3)
    # Box xyxy: [320-50, 240-100, 320+50, 240+100] = [270, 140, 370, 340]
    np.testing.assert_allclose(det["box"], [270.0, 140.0, 370.0, 340.0], atol=1e-2)

    # Test transposed input [1, 8400, 104]
    fused_trans = np.transpose(fused, (0, 2, 1))
    res_trans = postprocess([fused_trans], None, conf_thres=0.5, n_kpt=33)
    assert len(res_trans) == 1
    assert res_trans[0]["kpt_count"] == 33

    # Test invalid channels raises ContractError
    invalid_fused = np.zeros((1, 85, 8400), dtype=np.float32)
    with pytest.raises(ContractError):
        postprocess([invalid_fused], None, conf_thres=0.5)

