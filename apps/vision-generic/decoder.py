"""Multi-layout YOLO RKNN head decoder outputting exact model_norm & frame_norm boxes."""
from __future__ import annotations

from dataclasses import dataclass
from typing import Mapping, Sequence

import numpy as np

DFL_BINS = 16
MAX_PRE_NMS = 1000


@dataclass(frozen=True)
class LetterboxGeom:
    """Exact integer letterbox geometry matching vb::letterbox_fit (banker's round)."""

    src_w: int
    src_h: int
    model_w: int
    model_h: int
    scale: float
    pad_x: float
    pad_y: float
    align: int = 0  # 0=center, 1=top_left

    @classmethod
    def fit(cls, src_w: int, src_h: int, model_w: int, model_h: int | None = None, align: int = 0) -> "LetterboxGeom":
        mw = int(model_w)
        mh = int(model_w if model_h is None else model_h)
        if src_w <= 0 or src_h <= 0 or mw <= 0 or mh <= 0:
            raise ValueError("letterbox dimensions must be positive")
        scale = min(mw / src_w, mh / src_h)
        sw = round(src_w * scale)
        sh = round(src_h * scale)
        pad_x = float((mw - sw) // 2) if align == 0 else 0.0
        pad_y = float((mh - sh) // 2) if align == 0 else 0.0
        return cls(int(src_w), int(src_h), mw, mh, float(scale), pad_x, pad_y, int(align))

    def model_norm_to_frame_norm(self, cx: float, cy: float, w: float, h: float) -> list[float]:
        x1 = ((cx - w * 0.5) * self.model_w - self.pad_x) / self.scale / self.src_w
        y1 = ((cy - h * 0.5) * self.model_h - self.pad_y) / self.scale / self.src_h
        x2 = ((cx + w * 0.5) * self.model_w - self.pad_x) / self.scale / self.src_w
        y2 = ((cy + h * 0.5) * self.model_h - self.pad_y) / self.scale / self.src_h
        x1 = min(max(x1, 0.0), 1.0)
        y1 = min(max(y1, 0.0), 1.0)
        x2 = min(max(x2, 0.0), 1.0)
        y2 = min(max(y2, 0.0), 1.0)
        return [float((x1 + x2) * 0.5), float((y1 + y2) * 0.5), float(x2 - x1), float(y2 - y1)]


def _nms(boxes: np.ndarray, scores: np.ndarray, iou_thr: float) -> list[int]:
    if boxes.shape[0] == 0:
        return []
    x1, y1, x2, y2 = boxes[:, 0], boxes[:, 1], boxes[:, 2], boxes[:, 3]
    areas = np.maximum(0.0, x2 - x1) * np.maximum(0.0, y2 - y1)
    order = scores.argsort()[::-1]
    keep: list[int] = []
    while order.size > 0:
        i = int(order[0])
        keep.append(i)
        if order.size == 1:
            break
        rest = order[1:]
        xx1 = np.maximum(x1[i], x1[rest])
        yy1 = np.maximum(y1[i], y1[rest])
        xx2 = np.minimum(x2[i], x2[rest])
        yy2 = np.minimum(y2[i], y2[rest])
        inter = np.maximum(0.0, xx2 - xx1) * np.maximum(0.0, yy2 - yy1)
        iou = inter / np.maximum(areas[i] + areas[rest] - inter, 1e-9)
        order = rest[iou <= iou_thr]
    return keep


def _dfl_distances(dist_logits: np.ndarray) -> np.ndarray:
    reshaped = dist_logits.reshape(4, DFL_BINS, -1).astype(np.float32)
    reshaped -= reshaped.max(axis=1, keepdims=True)
    weights = np.exp(reshaped)
    weights /= weights.sum(axis=1, keepdims=True)
    return np.tensordot(np.arange(DFL_BINS, dtype=np.float32), weights, axes=([0], [1]))


def _as_nchw(arr: np.ndarray) -> np.ndarray:
    if arr.ndim != 4:
        raise ValueError(f"expected 4-D zoo branch tensor, got shape {arr.shape}")
    return arr if arr.shape[1] == 4 * DFL_BINS else np.transpose(arr, (0, 3, 1, 2))


def _filter_and_nms(
    boxes_px: np.ndarray,
    cls_scores: np.ndarray,
    conf_thr: float,
    iou_thr: float,
    geom: LetterboxGeom,
    classes_filter: Sequence[int] | None,
) -> list[dict]:
    if boxes_px.shape[0] == 0:
        return []
    allowed = set(classes_filter) if classes_filter else None
    cls_ids = cls_scores.argmax(axis=1)
    scores = cls_scores[np.arange(cls_scores.shape[0]), cls_ids]
    mask = scores >= conf_thr
    if allowed is not None:
        mask &= np.isin(cls_ids, list(allowed))
    if not np.any(mask):
        return []
    boxes_px, scores, cls_ids = boxes_px[mask], scores[mask], cls_ids[mask]
    if scores.size > MAX_PRE_NMS:
        top = np.argpartition(scores, -MAX_PRE_NMS)[-MAX_PRE_NMS:]
        boxes_px, scores, cls_ids = boxes_px[top], scores[top], cls_ids[top]

    dets: list[dict] = []
    for cid in np.unique(cls_ids):
        cid_i = int(cid)
        idx = np.flatnonzero(cls_ids == cid_i)
        for k in _nms(boxes_px[idx], scores[idx], iou_thr):
            x1, y1, x2, y2 = boxes_px[idx[k]]
            mcx = float((x1 + x2) * 0.5) / geom.model_w
            mcy = float((y1 + y2) * 0.5) / geom.model_h
            mw = float(max(0.0, x2 - x1)) / geom.model_w
            mh = float(max(0.0, y2 - y1)) / geom.model_h
            fn = geom.model_norm_to_frame_norm(mcx, mcy, mw, mh)
            if fn[2] <= 0.0 or fn[3] <= 0.0:
                continue
            dets.append({
                "cx": mcx, "cy": mcy, "w": mw, "h": mh,
                "score": float(scores[idx[k]]), "class_id": cid_i,
                "frame_norm": fn,
            })
    dets.sort(key=lambda d: d["score"], reverse=True)
    return dets


def _decode_concat_xywh(
    box_4n: np.ndarray,
    cls_cn: np.ndarray,
    geom: LetterboxGeom,
    conf_thr: float,
    iou_thr: float,
    classes_filter: Sequence[int] | None,
) -> list[dict]:
    cx, cy, w, h = box_4n[0], box_4n[1], box_4n[2], box_4n[3]
    boxes_px = np.stack([cx - w * 0.5, cy - h * 0.5, cx + w * 0.5, cy + h * 0.5], axis=1)
    scores = cls_cn.T.astype(np.float32)
    if scores.size and (float(scores.min()) < 0.0 or float(scores.max()) > 1.0):
        scores = 1.0 / (1.0 + np.exp(-scores))
    return _filter_and_nms(boxes_px, scores, conf_thr, iou_thr, geom, classes_filter)


def _decode_zoo_branches(
    outputs: Sequence[np.ndarray],
    geom: LetterboxGeom,
    conf_thr: float,
    iou_thr: float,
    classes_filter: Sequence[int] | None,
) -> list[dict]:
    if len(outputs) % 3 != 0 or len(outputs) not in (6, 9):
        raise ValueError(f"unsupported multi-output head count: {len(outputs)}")
    per_branch = len(outputs) // 3
    allowed = set(classes_filter) if classes_filter else None
    boxes_all, scores_all = [], []
    for b in range(3):
        raw_dist = outputs[per_branch * b]
        nhwc = raw_dist.shape[1] != 4 * DFL_BINS
        if nhwc and raw_dist.shape[3] != 4 * DFL_BINS:
            raise ValueError(f"unexpected zoo box branch shape: {raw_dist.shape}")
        dist = (np.transpose(raw_dist, (0, 3, 1, 2)) if nhwc else raw_dist)[0]
        raw_cls = outputs[per_branch * b + 1]
        cls = (np.transpose(raw_cls, (0, 3, 1, 2)) if nhwc else raw_cls)[0]
        gh, gw = cls.shape[1], cls.shape[2]
        cand = cls[sorted(c for c in allowed if 0 <= c < cls.shape[0])] if allowed else cls
        if cand.size == 0:
            continue
        rows, cols = np.nonzero(cand.max(axis=0) >= conf_thr)
        if rows.size == 0:
            continue
        distances = _dfl_distances(dist[:, rows, cols])
        stride = geom.model_w / gh
        cx = cols.astype(np.float32) + 0.5
        cy = rows.astype(np.float32) + 0.5
        boxes_all.append(np.stack([
            (cx - distances[0]) * stride, (cy - distances[1]) * stride,
            (cx + distances[2]) * stride, (cy + distances[3]) * stride,
        ], axis=1))
        scores_all.append(cls[:, rows, cols].T.astype(np.float32))
    if not boxes_all:
        return []
    return _filter_and_nms(np.concatenate(boxes_all), np.concatenate(scores_all), conf_thr, iou_thr, geom, classes_filter)


def decode_outputs(
    outputs: Sequence[np.ndarray],
    geom: LetterboxGeom,
    *,
    conf_thr: float = 0.35,
    iou_thr: float = 0.45,
    classes_filter: Sequence[int] | None = None,
) -> list[dict]:
    """Dispatch single-output, split (box, cls), or zoo multi-branch head decoding."""
    arrs = [np.asarray(o, dtype=np.float32) for o in outputs]
    if len(arrs) == 1:
        pred = np.squeeze(arrs[0], axis=0) if arrs[0].ndim == 3 else arrs[0]
        if pred.ndim != 2:
            raise ValueError(f"unexpected single head shape: {arrs[0].shape}")
        if pred.shape[0] > pred.shape[1]:
            pred = pred.T
        if pred.shape[0] < 5:
            raise ValueError(f"expected >= 5 channels, got {pred.shape}")
        return _decode_concat_xywh(pred[:4], pred[4:], geom, conf_thr, iou_thr, classes_filter)
    if len(arrs) == 2:
        b, c = (np.squeeze(x, axis=0) if x.ndim == 3 else x for x in arrs)
        if b.ndim == 2 and c.ndim == 2:
            if b.shape[0] != 4 and b.shape[1] == 4:
                b, c = b.T, c.T
            if b.shape[0] == 4 and b.shape[1] == c.shape[1]:
                return _decode_concat_xywh(b, c, geom, conf_thr, iou_thr, classes_filter)
        raise ValueError(f"unexpected 2-output head shapes: {[a.shape for a in arrs]}")
    return _decode_zoo_branches(arrs, geom, conf_thr, iou_thr, classes_filter)


def label_for(class_id: int, labels: Mapping[str, str]) -> str:
    return labels.get(str(class_id), str(class_id))
