#!/usr/bin/env python3
"""
remote_rknn_official_eval.py -- Run RKNN INT8 inference using official kit postprocess.
"""

import glob
import json
import os
import sys
from pathlib import Path
import cv2
import numpy as np
from rknnlite.api import RKNNLite

sys.path.insert(0, "/userdata")
from kit.runtime.preprocess import LetterboxInfo
from kit.runtime.postprocess.pose import postprocess


def letterbox_uint8(img, target_size=640):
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
    meta = LetterboxInfo(scale=scale, pad_w=pad_w, pad_h=pad_h, orig_w=w, orig_h=h)
    return rgb, meta


def main():
    model_path = "/userdata/models/yolo11n_pose_33kpt_industrial_rv1126b_int8.rknn"
    rknn = RKNNLite(verbose=False)
    rknn.load_rknn(model_path)
    rknn.init_runtime()

    img_dir = "/tmp/eval_images"
    image_paths = sorted(glob.glob(f"{img_dir}/*.jpg"))

    results = {}
    print(f"[rknn_eval] Evaluating {len(image_paths)} images with kit postprocess...")
    for p in image_paths:
        name = os.path.basename(p)
        bgr = cv2.imread(p)
        if bgr is None:
            continue
        rgb, meta = letterbox_uint8(bgr, 640)
        rgb_input = rgb[None, ...].astype(np.uint8)
        outs = rknn.inference(inputs=[rgb_input])

        # Official postprocess
        dets = postprocess(outs, info=meta, conf_thres=0.25, n_kpt=33)
        if dets:
            best = max(dets, key=lambda d: d["score"])
            results[name] = {
                "box": [float(x) for x in best["box"]],
                "score": float(best["score"]),
                "kpts": [[float(k[0]), float(k[1]), float(k[2])] for k in best["keypoints"]],
            }
            print(f"  {name}: detected score={best['score']:.3f}, box={best['box']}")
        else:
            results[name] = None
            print(f"  {name}: no detection")

    out_file = "/tmp/rknn_eval_results_official.json"
    with open(out_file, "w") as f:
        json.dump(results, f, indent=2)
    print(f"[rknn_eval] Done. Saved to {out_file}")
    rknn.release()


if __name__ == "__main__":
    main()
