"""
YOLO-pose (YOLOv8-pose / YOLO11-pose) post-processing for reCamera Pro. Pure numpy.

Mirrors the "filter first, decode second" style of detect.py. Handles the raw
multi-branch head produced by extracting the 9 leaf Conv outputs before the
in-graph concat/decode (see models/convert/export_pose.py):

    per FPN stride s in {8, 16, 32}:
        box branch  [1, 64, H, W]   -> DFL(reg_max=16) -> l,t,r,b distances
        cls branch  [1,  1, H, W]   -> person score (single class)
        kpt branch  [1, 51|99, H, W]-> 17 or 33 keypoints, each (x, y, conf)

Keypoint decode (ultralytics convention, anchors = grid + 0.5, so
anchors - 0.5 is the integer grid index):
    kx = (raw_x * 2.0 + gx) * stride
    ky = (raw_y * 2.0 + gy) * stride
    kc = sigmoid(raw_conf)

Keypoint topologies:
    - 17 keypoints (51 channels): standard COCO-17 keypoint definition
      (nose, eyes, ears, shoulders, elbows, wrists, hips, knees, ankles).
    - 33 keypoints (99 channels): aligned with MediaPipe BlazePose 33-point topology
      (0: nose, 1-3: left eye inner/center/outer, 4-6: right eye inner/center/outer,
       7: left ear, 8: right ear, 9: mouth left, 10: mouth right,
       11: left shoulder, 12: right shoulder, 13: left elbow, 14: right elbow,
       15: left wrist, 16: right wrist, 17: left pinky, 18: right pinky,
       19: left index, 20: right index, 21: left thumb, 22: right thumb,
       23: left hip, 24: right hip, 25: left knee, 26: right knee,
       27: left ankle, 28: right ankle, 29: left heel, 30: right heel,
       31: left foot index, 32: right foot index).

Output: list of dicts
    {box:[x1,y1,x2,y2], score:float, keypoints:[[x,y,conf] * N], kpt_count:int}
with boxes AND keypoints mapped back to the ORIGINAL image via LetterboxInfo.
"""
from __future__ import annotations

from typing import Any, Sequence

import numpy as np

from kit.runtime.postprocess.detect import _sigmoid, _softmax, nms

N_KPT = 17
SUPPORTED_KPT_CHANNELS = {51, 99}
SUPPORTED_KPT_COUNTS = {17: 51, 33: 99}


class ContractError(ValueError):
    """Raised when pose head outputs violate the strict tensor schema contract."""
    pass


def _decode_pose(
    outputs: Sequence[np.ndarray],
    conf_thres: float,
    input_size: int = 640,
    reg_max: int = 16,
    n_kpt: int | None = None,
) -> tuple[np.ndarray, np.ndarray, np.ndarray]:
    """Decode raw pose head branches. Returns (xyxy, scores, keypoints).

    Strict contract:
      - Exactly 9 NCHW tensors (3 scales x 3 branches: box, cls, kpt).
      - kpt branch channels must be in whitelist: 51 (17 keypoints) or 99 (33 keypoints).
      - All 3 scales must share the exact same keypoint channel count.
      - Each scale (H, W) must match stride (input_size // H), with H == W.
      - Decoupled from input ordering: automatically pairs branches by spatial size and channels.

    Returns:
      xyxy: (M, 4) in letterbox input_size space.
      scores: (M,) person confidence scores.
      keypoints: (M, n_kpt, 3) in letterbox space (x, y, conf).
    """
    if outputs is None or not hasattr(outputs, "__len__") or len(outputs) not in (1, 9):
        raise ContractError(
            f"Expected 9 output tensors (rawhead 3 scales x 3 branches) or 1 output tensor (fused head), got "
            f"{len(outputs) if hasattr(outputs, '__len__') else type(outputs)}"
        )

    if input_size <= 0:
        raise ContractError(f"input_size must be positive, got {input_size}")

    if n_kpt is not None:
        if n_kpt not in SUPPORTED_KPT_COUNTS:
            raise ContractError(
                f"Unsupported n_kpt={n_kpt}. Supported keypoint counts are 17 (51 channels) or 33 (99 channels)"
            )
        expected_kpt_ch = SUPPORTED_KPT_COUNTS[n_kpt]
    else:
        expected_kpt_ch = None

    # ---- Branch 1: Single Fused Head Tensor [1, C, num_anchors] or [1, num_anchors, C] ----
    if len(outputs) == 1:
        arr = np.asarray(outputs[0])
        if arr.ndim != 3:
            raise ContractError(f"Fused output must be 3D tensor, got shape {arr.shape} (ndim={arr.ndim})")
        if arr.shape[0] != 1:
            raise ContractError(f"Fused output batch dimension must be 1, got shape {arr.shape}")

        if arr.shape[1] in (56, 104):
            # [1, C, N]
            pass
        elif arr.shape[2] in (56, 104):
            # [1, N, C] -> transpose to [1, C, N]
            arr = np.transpose(arr, (0, 2, 1))
        else:
            raise ContractError(
                f"Fused tensor channel count must be 56 (17 kpt) or 104 (33 kpt), got shape {arr.shape}"
            )

        c = arr.shape[1]
        resolved_n_kpt = (c - 5) // 3
        if n_kpt is not None and resolved_n_kpt != n_kpt:
            raise ContractError(
                f"Fused tensor channels indicate {resolved_n_kpt} keypoints (C={c}), but requested n_kpt={n_kpt}"
            )

        cx = arr[0, 0, :]
        cy = arr[0, 1, :]
        w = arr[0, 2, :]
        h = arr[0, 3, :]
        scores = arr[0, 4, :]
        kpts_raw = arr[0, 5:, :]  # [3 * resolved_n_kpt, N]

        # Sigmoid safeguard for scores and confidences if unactivated
        if float(scores.min()) < 0.0 or float(scores.max()) > 1.0:
            scores = _sigmoid(scores)

        keep = np.nonzero(scores >= conf_thres)[0]
        if keep.size == 0:
            return (
                np.zeros((0, 4), dtype=np.float32),
                np.zeros((0,), dtype=np.float32),
                np.zeros((0, resolved_n_kpt, 3), dtype=np.float32),
            )

        x1 = cx[keep] - w[keep] / 2.0
        y1 = cy[keep] - h[keep] / 2.0
        x2 = cx[keep] + w[keep] / 2.0
        y2 = cy[keep] + h[keep] / 2.0
        xyxy = np.stack([x1, y1, x2, y2], axis=1).astype(np.float32)

        # Reshape keypoints to (k, resolved_n_kpt, 3)
        kpts_sel = kpts_raw[:, keep].T.reshape(-1, resolved_n_kpt, 3).astype(np.float32)
        # Ensure keypoint visibility is [0, 1]
        if float(kpts_sel[:, :, 2].min()) < 0.0 or float(kpts_sel[:, :, 2].max()) > 1.0:
            kpts_sel[:, :, 2] = _sigmoid(kpts_sel[:, :, 2])

        return (xyxy, scores[keep].astype(np.float32), kpts_sel)

    # ---- Branch 2: 9 Leaf Conv Outputs (Raw Head) ----
    tensors: list[np.ndarray] = []
    by_scale: dict[tuple[int, int], list[np.ndarray]] = {}

    for idx, o in enumerate(outputs):
        arr = np.asarray(o)
        if arr.ndim != 4:
            raise ContractError(
                f"Tensor {idx} must be 4D NCHW, got shape {arr.shape} (ndim={arr.ndim})"
            )
        if arr.shape[0] != 1:
            raise ContractError(
                f"Tensor {idx} must have batch dimension 1, got shape {arr.shape}"
            )
        _, c, h, w = arr.shape
        if h != w:
            raise ContractError(
                f"Tensor {idx} has non-square spatial dimension {h}x{w}; square input required"
            )
        if input_size % h != 0:
            raise ContractError(
                f"Tensor {idx} spatial size {h} does not divide input_size {input_size}"
            )
        tensors.append(arr)
        by_scale.setdefault((h, w), []).append(arr)

    if len(by_scale) != 3:
        raise ContractError(
            f"Expected exactly 3 distinct spatial scales, got {len(by_scale)}: {list(by_scale.keys())}"
        )

    strides = {input_size // gh for (gh, _) in by_scale.keys()}
    if strides != {8, 16, 32}:
        raise ContractError(
            f"Derived strides set must be {{8, 16, 32}}, got {strides}"
        )

    kpt_channels_found: set[int] = set()

    for (gh, gw), s_tensors in by_scale.items():
        if len(s_tensors) != 3:
            raise ContractError(
                f"Scale {gh}x{gw} must contain exactly 3 branch tensors, got {len(s_tensors)}"
            )

        box_b = [t for t in s_tensors if t.shape[1] == 4 * reg_max]
        cls_b = [t for t in s_tensors if t.shape[1] == 1]
        kpt_b = [t for t in s_tensors if t.shape[1] in SUPPORTED_KPT_CHANNELS]

        if len(box_b) != 1:
            raise ContractError(
                f"Scale {gh}x{gw} must contain exactly 1 box branch (C={4 * reg_max}), found {len(box_b)}"
            )
        if len(cls_b) != 1:
            raise ContractError(
                f"Scale {gh}x{gw} must contain exactly 1 cls branch (C=1), found {len(cls_b)}"
            )
        if len(kpt_b) != 1:
            found_channels = [t.shape[1] for t in s_tensors]
            raise ContractError(
                f"Scale {gh}x{gw} must contain exactly 1 kpt branch (C in {SUPPORTED_KPT_CHANNELS}), "
                f"found {len(kpt_b)} (all channels in scale: {found_channels})"
            )

        kpt_channels_found.add(kpt_b[0].shape[1])

    if len(kpt_channels_found) != 1:
        raise ContractError(
            f"Keypoint channel count must be strictly identical across all 3 scales, found: {kpt_channels_found}"
        )

    actual_kpt_ch = next(iter(kpt_channels_found))
    if expected_kpt_ch is not None and actual_kpt_ch != expected_kpt_ch:
        raise ContractError(
            f"Tensors have kpt channel {actual_kpt_ch}, but n_kpt={n_kpt} requires {expected_kpt_ch}"
        )

    resolved_n_kpt = actual_kpt_ch // 3

    # Sort scales by spatial size descending (H descending -> stride ascending)
    sorted_scales = sorted(by_scale.keys(), key=lambda s: s[0], reverse=True)

    all_xyxy: list[np.ndarray] = []
    all_scores: list[np.ndarray] = []
    all_kpts: list[np.ndarray] = []
    proj = np.arange(reg_max, dtype=np.float32)

    for (gh, gw) in sorted_scales:
        s_tensors = by_scale[(gh, gw)]
        bd = [t for t in s_tensors if t.shape[1] == 4 * reg_max][0]
        cl = [t for t in s_tensors if t.shape[1] == 1][0]
        kp = [t for t in s_tensors if t.shape[1] == actual_kpt_ch][0]
        stride = input_size // gh
        n = gh * gw

        # ---- 1. cheap person scoring + threshold ----
        cls = cl.reshape(-1, n)
        best = cls.max(0)
        apply_sig = float(cls.min()) < 0.0 or float(best.max()) > 1.0
        scores = _sigmoid(best) if apply_sig else best
        keep = np.nonzero(scores >= conf_thres)[0]
        if keep.size == 0:
            continue

        gx = (keep % gw).astype(np.float32)
        gy = (keep // gw).astype(np.float32)

        # ---- 2. DFL box decode for survivors ----
        bd_sel = bd.reshape(4, reg_max, n)[:, :, keep].astype(np.float32)
        dist = (_softmax(bd_sel, axis=1) * proj[None, :, None]).sum(1)   # (4, k)
        l, t, r, b = dist[0], dist[1], dist[2], dist[3]
        x1 = (gx + 0.5 - l) * stride
        y1 = (gy + 0.5 - t) * stride
        x2 = (gx + 0.5 + r) * stride
        y2 = (gy + 0.5 + b) * stride

        # ---- 3. keypoint decode for survivors ----
        kp_sel = kp.reshape(resolved_n_kpt, 3, n)[:, :, keep].astype(np.float32)  # (n_kpt, 3, k)
        kx = (kp_sel[:, 0, :] * 2.0 + gx[None, :]) * stride
        ky = (kp_sel[:, 1, :] * 2.0 + gy[None, :]) * stride
        kc = _sigmoid(kp_sel[:, 2, :])
        kpts = np.stack([kx, ky, kc], axis=-1).transpose(1, 0, 2)                 # (k, n_kpt, 3)

        all_xyxy.append(np.stack([x1, y1, x2, y2], 1))
        all_scores.append(scores[keep])
        all_kpts.append(kpts)

    if not all_xyxy:
        return (
            np.zeros((0, 4), dtype=np.float32),
            np.zeros((0,), dtype=np.float32),
            np.zeros((0, resolved_n_kpt, 3), dtype=np.float32),
        )
    return (
        np.concatenate(all_xyxy, axis=0),
        np.concatenate(all_scores, axis=0),
        np.concatenate(all_kpts, axis=0),
    )


def postprocess(
    outputs: Sequence[np.ndarray],
    info: Any,
    conf_thres: float = 0.4,
    iou_thres: float = 0.45,
    input_size: int = 640,
    kpt_thres: float = 0.5,
    n_kpt: int | None = None,
) -> list[dict[str, Any]]:
    """
    outputs    : sequence of raw RKNN output tensors (strictly 9 branches: 3 scales x 3 branches).
    info       : preprocess.LetterboxInfo (scale + padding for un-letterboxing) or None.
    conf_thres : score threshold for person detection.
    iou_thres  : IoU threshold for NMS.
    input_size : letterbox model input resolution (typically 640).
    kpt_thres  : confidence threshold for keypoint visibility.
    n_kpt      : optional expected keypoint count (17 or 33). Raises ContractError on mismatch.
    Returns list of person dicts sorted by score descending:
        {box:[x1,y1,x2,y2], score:float, keypoints:[[x,y,conf]*N], kpt_count:int}
    Boxes and keypoints are in ORIGINAL-image pixel coordinates. Keypoints
    below `kpt_thres` keep their coordinates but the caller should treat their
    confidence as the visibility gate.
    """
    outputs = [np.asarray(o) for o in outputs]
    xyxy, scores, kpts = _decode_pose(
        outputs,
        conf_thres=conf_thres,
        input_size=input_size,
        n_kpt=n_kpt,
    )

    # single-class (person) NMS
    keep = nms(xyxy, scores, iou_thres)

    sx = float(info.scale) if info is not None else 1.0
    pad_w = float(info.pad_w) if info is not None else 0.0
    pad_h = float(info.pad_h) if info is not None else 0.0
    orig_w = float(info.orig_w) if info is not None else float(input_size)
    orig_h = float(info.orig_h) if info is not None else float(input_size)

    results: list[dict[str, Any]] = []
    for i in keep:
        x1, y1, x2, y2 = xyxy[i]
        bx1 = float(np.clip((x1 - pad_w) / sx, 0, orig_w))
        by1 = float(np.clip((y1 - pad_h) / sx, 0, orig_h))
        bx2 = float(np.clip((x2 - pad_w) / sx, 0, orig_w))
        by2 = float(np.clip((y2 - pad_h) / sx, 0, orig_h))

        kp_out = []
        for j in range(kpts.shape[1]):
            kx, ky, kc = kpts[i, j]
            ox = float(np.clip((kx - pad_w) / sx, 0, orig_w))
            oy = float(np.clip((ky - pad_h) / sx, 0, orig_h))
            kp_out.append([round(ox, 1), round(oy, 1), round(float(kc), 3)])

        results.append({
            "box": [round(bx1, 1), round(by1, 1), round(bx2, 1), round(by2, 1)],
            "score": round(float(scores[i]), 4),
            "keypoints": kp_out,
            "kpt_count": len(kp_out),
        })
    results.sort(key=lambda d: d["score"], reverse=True)
    return results
