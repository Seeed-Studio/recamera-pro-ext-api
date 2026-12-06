#!/usr/bin/env python3
"""
remote_rknn_eval.py -- Run real-hardware INT8 inference on RV1126B NPU and record raw keypoint predictions.
"""

import glob
import json
import os
import cv2
import numpy as np
from rknnlite.api import RKNNLite


def _sigmoid(x):
    return 1.0 / (1.0 + np.exp(-np.clip(x, -60.0, 60.0)))


def _softmax(x, axis=-1):
    ex = np.exp(x - np.max(x, axis=axis, keepdims=True))
    return ex / np.sum(ex, axis=axis, keepdims=True)


def letterbox(img, target_size=640):
    h, w = img.shape[:2]
    scale = min(target_size / h, target_size / w)
    nh, nw = int(round(h * scale)), int(round(w * scale))
    resized = cv2.resize(img, (nw, nh), interpolation=cv2.INTER_LINEAR)
    pad_h = (target_size - nh) / 2.0
    pad_w = (target_size - nw) / 2.0
    top, bottom = int(round(pad_h - 0.1)), int(round(pad_h + 0.1))
    left, right = int(round(pad_w - 0.1)), int(round(pad_w + 0.1))
    padded = cv2.copyMakeBorder(resized, top, bottom, left, right, cv2.BORDER_CONSTANT, value=(114, 114, 114))
    rgb = cv2.cvtColor(padded, cv2.COLOR_BGR2RGB)
    return rgb, (scale, pad_w, pad_h, w, h)


def decode_predictions(outputs, meta, conf_thres=0.3):
    scale, pad_w, pad_h, orig_w, orig_h = meta
    by_scale = {}
    for o in outputs:
        # Expected shapes: [1, C, H, W]
        arr = np.asarray(o)
        _, c, h, w = arr.shape
        by_scale.setdefault(h, []).append(arr)

    all_boxes, all_scores, all_kpts = [], [], []
    proj = np.arange(16, dtype=np.float32)

    for h_size in sorted(by_scale.keys(), reverse=True):
        s_tensors = by_scale[h_size]
        bd = [t for t in s_tensors if t.shape[1] == 64][0]
        cl = [t for t in s_tensors if t.shape[1] == 1][0]
        kp = [t for t in s_tensors if t.shape[1] == 99][0]
        stride = 640 // h_size
        n = h_size * h_size

        cls = cl.reshape(-1, n)
        best = cls.max(0)
        apply_sig = float(cls.min()) < 0.0 or float(best.max()) > 1.0
        scores = _sigmoid(best) if apply_sig else best
        keep = np.nonzero(scores >= conf_thres)[0]
        if keep.size == 0:
            continue

        gx = (keep % h_size).astype(np.float32)
        gy = (keep // h_size).astype(np.float32)

        bd_sel = bd.reshape(4, 16, n)[:, :, keep].astype(np.float32)
        dist = (_softmax(bd_sel, axis=1) * proj[None, :, None]).sum(1)
        l, t, r, b = dist[0], dist[1], dist[2], dist[3]
        x1 = (gx + 0.5 - l) * stride
        y1 = (gy + 0.5 - t) * stride
        x2 = (gx + 0.5 + r) * stride
        y2 = (gy + 0.5 + b) * stride

        kp_sel = kp.reshape(33, 3, n)[:, :, keep].astype(np.float32)
        kx = (kp_sel[:, 0, :] * 2.0 + gx[None, :]) * stride
        ky = (kp_sel[:, 1, :] * 2.0 + gy[None, :]) * stride
        kc = _sigmoid(kp_sel[:, 2, :])
        kpts = np.stack([kx, ky, kc], axis=-1).transpose(1, 0, 2)

        for i in range(len(keep)):
            abs_x1 = max(0.0, (x1[i] - pad_w) / scale)
            abs_y1 = max(0.0, (y1[i] - pad_h) / scale)
            abs_x2 = min(float(orig_w), (x2[i] - pad_w) / scale)
            abs_y2 = min(float(orig_h), (y2[i] - pad_h) / scale)
            abs_box = [abs_x1, abs_y1, abs_x2, abs_y2]

            kpts_inst = []
            for j in range(33):
                abs_kx = (kpts[i, j, 0] - pad_w) / scale
                abs_ky = (kpts[i, j, 1] - pad_h) / scale
                kpts_inst.append([float(abs_kx), float(abs_ky), float(kpts[i, j, 2])])

            all_boxes.append(abs_box)
            all_scores.append(float(scores[keep[i]]))
            all_kpts.append(kpts_inst)

    if not all_scores:
        return None

    # Pick top instance
    best_idx = np.argmax(all_scores)
    return {
        "box": all_boxes[best_idx],
        "score": all_scores[best_idx],
        "kpts": all_kpts[best_idx],
    }


def main():
    model_path = "/userdata/models/yolo11n_pose_33kpt_industrial_rv1126b_int8.rknn"
    rknn = RKNNLite(verbose=False)
    rknn.load_rknn(model_path)
    rknn.init_runtime()

    img_dir = "/tmp/eval_images"
    image_paths = sorted(glob.glob(f"{img_dir}/*.jpg"))

    results = {}
    print(f"[rknn_eval] Running real INT8 inference on {len(image_paths)} images...")
    for p in image_paths:
        name = os.path.basename(p)
        bgr = cv2.imread(p)
        if bgr is None:
            continue
        rgb, meta = letterbox(bgr, 640)
        # Baked RKNN model expects raw UINT8 [1, 640, 640, 3] RGB
        rgb_input = rgb[None, ...].astype(np.uint8)
        outs = rknn.inference(inputs=[rgb_input])
        pred = decode_predictions(outs, meta, conf_thres=0.25)
        results[name] = pred
        print(f"  {name}: detected={pred is not None} (score={pred['score'] if pred else 0.0:.3f})")

    out_file = "/tmp/rknn_eval_results.json"
    with open(out_file, "w") as f:
        json.dump(results, f, indent=2)
    print(f"[rknn_eval] Done. Results written to {out_file}")
    rknn.release()


if __name__ == "__main__":
    main()
