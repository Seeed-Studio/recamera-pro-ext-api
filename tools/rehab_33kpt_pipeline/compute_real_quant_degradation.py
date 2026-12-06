#!/usr/bin/env python3
"""
compute_real_quant_degradation.py -- Ground-truth Driven Real Hardware INT8 vs FP32 Degradation Benchmark.
"""

import json
from pathlib import Path
import cv2
import numpy as np
import onnxruntime as ort

TRUNK_INDICES = [0, 11, 12, 23, 24]
UPPER_LIMB_INDICES = [13, 14, 15, 16, 17, 18, 19, 20, 21, 22]
LOWER_LIMB_INDICES = [25, 26, 27, 28]
FEET_FINE_INDICES = [29, 30, 31, 32]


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
    rgb = cv2.cvtColor(padded, cv2.COLOR_BGR2RGB).astype(np.float32) / 255.0
    blob = np.transpose(rgb, (2, 0, 1))[None, ...]
    return blob, (scale, pad_w, pad_h, w, h)


def decode_fused(arr, meta, conf_thres=0.25):
    scale, pad_w, pad_h, orig_w, orig_h = meta
    arr = arr[0]  # [104, 8400]
    scores = arr[4, :]
    keep = np.nonzero(scores >= conf_thres)[0]
    if keep.size == 0:
        return None
    best_idx = keep[np.argmax(scores[keep])]
    cx, cy, bw, bh = arr[0:4, best_idx]
    x1 = max(0.0, (cx - bw / 2.0 - pad_w) / scale)
    y1 = max(0.0, (cy - bh / 2.0 - pad_h) / scale)
    x2 = min(float(orig_w), (cx + bw / 2.0 - pad_w) / scale)
    y2 = min(float(orig_h), (cy + bh / 2.0 - pad_h) / scale)
    box = [x1, y1, x2, y2]
    kpts = []
    for j in range(33):
        kx = (arr[5 + j * 3, best_idx] - pad_w) / scale
        ky = (arr[5 + j * 3 + 1, best_idx] - pad_h) / scale
        kc = float(arr[5 + j * 3 + 2, best_idx])
        kpts.append([kx, ky, kc])
    return {"box": box, "score": float(scores[best_idx]), "kpts": kpts}


def compute_iou(b1, b2):
    x1 = max(b1[0], b2[0])
    y1 = max(b1[1], b2[1])
    x2 = min(b1[2], b2[2])
    y2 = min(b1[3], b2[3])
    inter = max(0.0, x2 - x1) * max(0.0, y2 - y1)
    a1 = (b1[2] - b1[0]) * (b1[3] - b1[1])
    a2 = (b2[2] - b2[0]) * (b2[3] - b2[1])
    u = a1 + a2 - inter
    return float(inter / u) if u > 0 else 0.0


def main():
    import argparse
    parser = argparse.ArgumentParser(description="Compute real RKNN INT8 vs ONNX FP32 quantization degradation")
    parser.add_argument("--root", type=Path, default=Path(__file__).resolve().parents[2])
    parser.add_argument("--img-dir", type=Path, required=True, help="Directory containing evaluation images")
    args = parser.parse_args()

    root = args.root
    onnx_path = root / "examples/13-rehab-posture-analysis/models/yolo11n_pose_33kpt_fused_640.onnx"
    int8_json = root / "examples/13-rehab-posture-analysis/models/rknn_int8_real_eval.json"
    img_dir = args.img_dir

    with open(int8_json, "r") as f:
        rknn_data = json.load(f)

    sess = ort.InferenceSession(str(onnx_path), providers=["CPUExecutionProvider"])
    in_name = sess.get_inputs()[0].name

    ious = []
    score_diffs = []
    all_kpt_errs = []
    trunk_errs = []
    upper_errs = []
    lower_errs = []
    feet_errs = []

    pck05_matches = 0
    pck10_matches = 0
    total_evaluated_kpts = 0

    valid_pairs = 0

    for name, int8_pred in rknn_data.items():
        if int8_pred is None:
            continue
        img_p = img_dir / name
        if not img_p.exists():
            continue

        bgr = cv2.imread(str(img_p))
        if bgr is None:
            continue

        blob, meta = letterbox(bgr)
        outs = sess.run(None, {in_name: blob})
        fp32_pred = decode_fused(outs[0], meta, conf_thres=0.25)
        if fp32_pred is None:
            continue

        valid_pairs += 1

        # Box IOU & score diff
        b_fp32 = np.array(fp32_pred["box"])
        b_int8 = np.array(int8_pred["box"])
        iou = compute_iou(b_fp32, b_int8)
        ious.append(iou)
        score_diffs.append(abs(fp32_pred["score"] - int8_pred["score"]))

        # Torso diameter for PCK
        bw = b_fp32[2] - b_fp32[0]
        bh = b_fp32[3] - b_fp32[1]
        torso = max(bw, bh)
        th_05 = 0.05 * torso
        th_10 = 0.10 * torso

        k_fp32 = np.array(fp32_pred["kpts"])[:, :2]  # [33, 2]
        k_int8 = np.array(int8_pred["kpts"])[:, :2]

        l2 = np.linalg.norm(k_fp32 - k_int8, axis=1)  # [33]
        all_kpt_errs.extend(l2.tolist())
        trunk_errs.extend(l2[TRUNK_INDICES].tolist())
        upper_errs.extend(l2[UPPER_LIMB_INDICES].tolist())
        lower_errs.extend(l2[LOWER_LIMB_INDICES].tolist())
        feet_errs.extend(l2[FEET_FINE_INDICES].tolist())

        for err in l2:
            total_evaluated_kpts += 1
            if err <= th_05:
                pck05_matches += 1
            if err <= th_10:
                pck10_matches += 1

    report = {
        "valid_instance_pairs": valid_pairs,
        "total_keypoints_evaluated": total_evaluated_kpts,
        "box_metrics": {
            "mean_iou_retention": round(float(np.mean(ious)), 4),
            "mean_score_discrepancy": round(float(np.mean(score_diffs)), 4),
            "iou_retention_pct": round(float(np.mean(ious)) * 100.0, 2),
        },
        "keypoint_pixel_errors": {
            "overall_mean_l2_px": round(float(np.mean(all_kpt_errs)), 2),
            "p50_l2_px": round(float(np.percentile(all_kpt_errs, 50)), 2),
            "p90_l2_px": round(float(np.percentile(all_kpt_errs, 90)), 2),
            "p95_l2_px": round(float(np.percentile(all_kpt_errs, 95)), 2),
        },
        "anatomical_regions_l2_px": {
            "trunk_and_spine": round(float(np.mean(trunk_errs)), 2),
            "upper_limbs": round(float(np.mean(upper_errs)), 2),
            "lower_limbs_core": round(float(np.mean(lower_errs)), 2),
            "feet_and_toes_fine": round(float(np.mean(feet_errs)), 2),
        },
        "pck_accuracy_retention": {
            "pck_at_05": round(pck05_matches / total_evaluated_kpts, 4),
            "pck_at_10": round(pck10_matches / total_evaluated_kpts, 4),
            "pck05_retention_pct": round((pck05_matches / total_evaluated_kpts) * 100.0, 2),
            "pck10_retention_pct": round((pck10_matches / total_evaluated_kpts) * 100.0, 2),
        }
    }

    out_rep = root / "examples/13-rehab-posture-analysis/models/real_quantization_degradation_report.json"
    with open(out_rep, "w") as f:
        json.dump(report, f, indent=2)

    print("==================================================================")
    print("      REAL HARDWARE INT8 VS FP32 QUANTIZATION AUDIT REPORT        ")
    print("==================================================================")
    print(f"Matched Person Instances:       {report['valid_instance_pairs']} ({total_evaluated_kpts} keypoints)")
    print(f"Detection Box Mean IoU:         {report['box_metrics']['mean_iou_retention']:.4f} ({report['box_metrics']['iou_retention_pct']}%)")
    print(f"Keypoint Mean Pixel Error:      {report['keypoint_pixel_errors']['overall_mean_l2_px']} px")
    print(f"  - P50 Error:                  {report['keypoint_pixel_errors']['p50_l2_px']} px")
    print(f"  - P90 Error:                  {report['keypoint_pixel_errors']['p90_l2_px']} px")
    print(f"  - P95 Error:                  {report['keypoint_pixel_errors']['p95_l2_px']} px")
    print(f"Anatomical Subgroups Error:")
    print(f"  - Trunk & Spine:              {report['anatomical_regions_l2_px']['trunk_and_spine']} px")
    print(f"  - Lower Limbs (Hip/Knee):     {report['anatomical_regions_l2_px']['lower_limbs_core']} px")
    print(f"  - Upper Limbs (Elbow/Wrist):  {report['anatomical_regions_l2_px']['upper_limbs']} px")
    print(f"  - Feet & Toes Fine:           {report['anatomical_regions_l2_px']['feet_and_toes_fine']} px")
    print(f"Accuracy Retention:")
    print(f"  - PCK@0.05 Retention:         {report['pck_accuracy_retention']['pck05_retention_pct']}%")
    print(f"  - PCK@0.10 Retention:         {report['pck_accuracy_retention']['pck10_retention_pct']}%")
    print(f"Report written to:              {out_rep}")
    print("==================================================================")


if __name__ == "__main__":
    main()
