"""
Single-class face detection post-processing for reCamera Pro. Pure numpy.

Supports two rawhead layouts behind one uniform `postprocess()` entry point:

  1. **YuNet (MIT, OpenCV Zoo, 12 tensors)** — default commercially clean face
     detector (`yunet_face_640_fp16.rknn`), strides {8, 16, 32}:
        cls_{8,16,32}   [1, N_s, 1]
        obj_{8,16,32}   [1, N_s, 1]
        bbox_{8,16,32}  [1, N_s, 4]   -> (dx, dy, log_w, log_h) in stride units
        kps_{8,16,32}   [1, N_s, 10]  -> 5 facial landmarks (optional)
     score = sqrt(clip(cls, 0, 1) * clip(obj, 0, 1))

  2. **Legacy 6-tensor DFL rawhead** (3x box-DFL [1,64,g,g] + 3x cls [1,1,g,g]),
     kept for backwards compatibility with existing callers/tests.

Returns face dicts sorted by score descending, boxes in ORIGINAL-image pixels:

    [{ "box":[x1,y1,x2,y2], "score":float }]
"""
from __future__ import annotations

from typing import List, Tuple

import numpy as np

from kit.runtime.postprocess.detect import _decode_dfl, nms

_YUNET_STRIDES: Tuple[int, int, int] = (8, 16, 32)


def _unletterbox_results(xyxy: np.ndarray, scores: np.ndarray,
                         keep: List[int], info) -> List[dict]:
    results = []
    for i in keep:
        x1, y1, x2, y2 = xyxy[i]
        x1 = float(np.clip((x1 - info.pad_w) / info.scale, 0, info.orig_w))
        y1 = float(np.clip((y1 - info.pad_h) / info.scale, 0, info.orig_h))
        x2 = float(np.clip((x2 - info.pad_w) / info.scale, 0, info.orig_w))
        y2 = float(np.clip((y2 - info.pad_h) / info.scale, 0, info.orig_h))
        results.append({
            "box": [round(x1, 1), round(y1, 1), round(x2, 1), round(y2, 1)],
            "score": round(float(scores[i]), 4),
        })
    results.sort(key=lambda d: d["score"], reverse=True)
    return results


def _as_yunet_2d(arr: np.ndarray, n_cells: int, channels: int, label: str) -> np.ndarray:
    """Validate and normalize a YuNet head tensor to shape (n_cells, channels)."""
    if arr.ndim == 3 and arr.shape == (1, n_cells, channels):
        return arr[0]
    if arr.ndim == 2 and arr.shape == (n_cells, channels):
        return arr
    raise ValueError(
        f"YuNet {label} expected shape (1, {n_cells}, {channels}) or ({n_cells}, {channels}), "
        f"got {arr.shape}"
    )


def postprocess_yunet(outputs, info, conf_thres: float = 0.5,
                      iou_thres: float = 0.45,
                      input_size: int = 640) -> List[dict]:
    """Decode the 12-tensor OpenCV Zoo YuNet output into face boxes.

    outputs : [cls_8, cls_16, cls_32, obj_8, obj_16, obj_32,
               bbox_8, bbox_16, bbox_32, kps_8, kps_16, kps_32].
              Verified RV1126B RKNN output contract: (1, N_s, C) per head.
    info    : preprocess.LetterboxInfo (scale + padding for un-letterboxing).
    """
    arrs = [np.asarray(o, dtype=np.float32) for o in outputs]
    if len(arrs) != 12:
        raise ValueError(f"YuNet expects 12 output tensors, got {len(arrs)}")

    all_xyxy = []
    all_scores = []
    for idx, stride in enumerate(_YUNET_STRIDES):
        gw = input_size // stride
        gh = input_size // stride
        n_cells = gw * gh
        cls = _as_yunet_2d(arrs[idx], n_cells, 1, f"cls_{stride}")[:, 0]
        obj = _as_yunet_2d(arrs[idx + 3], n_cells, 1, f"obj_{stride}")[:, 0]
        bbox = _as_yunet_2d(arrs[idx + 6], n_cells, 4, f"bbox_{stride}")
        _as_yunet_2d(arrs[idx + 9], n_cells, 10, f"kps_{stride}")

        scores = np.sqrt(np.clip(cls, 0.0, 1.0) * np.clip(obj, 0.0, 1.0))
        mask = scores >= conf_thres
        if not np.any(mask):
            continue

        indices = np.nonzero(mask)[0]
        rows = (indices // gw).astype(np.float32)
        cols = (indices % gw).astype(np.float32)
        b = bbox[indices]

        cx = (cols + b[:, 0]) * stride
        cy = (rows + b[:, 1]) * stride
        bw = np.exp(np.clip(b[:, 2], -10.0, 10.0)) * stride
        bh = np.exp(np.clip(b[:, 3], -10.0, 10.0)) * stride
        xyxy = np.stack(
            [cx - bw * 0.5, cy - bh * 0.5, cx + bw * 0.5, cy + bh * 0.5],
            axis=1,
        )
        all_xyxy.append(xyxy)
        all_scores.append(scores[indices])

    if not all_xyxy:
        return []

    xyxy = np.concatenate(all_xyxy, axis=0)
    scores = np.concatenate(all_scores, axis=0)
    keep = nms(xyxy, scores, iou_thres)
    return _unletterbox_results(xyxy, scores, keep, info)


def postprocess(outputs, info, conf_thres: float = 0.5, iou_thres: float = 0.45,
                input_size: int = 640) -> List[dict]:
    """Decode raw face detector outputs (12-tensor YuNet or 6-tensor DFL).

    outputs : list of raw RKNN tensors.
    info    : preprocess.LetterboxInfo (scale + padding for un-letterboxing).
    Returns face dicts sorted by score descending, boxes in original-frame px.
    """
    outputs = [np.asarray(o) for o in outputs]
    if len(outputs) == 12:
        return postprocess_yunet(outputs, info, conf_thres=conf_thres,
                                 iou_thres=iou_thres, input_size=input_size)

    # Legacy 6-tensor DFL rawhead (nc=1 -> 64-ch box + 1-ch class per stride).
    xyxy, scores, _cls = _decode_dfl(outputs, conf_thres, input_size, nc=1)
    keep = nms(xyxy, scores, iou_thres)   # single class => global NMS
    return _unletterbox_results(xyxy, scores, keep, info)
