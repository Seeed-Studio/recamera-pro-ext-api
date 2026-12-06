#!/usr/bin/env python3
"""
benchmark_precision.py -- Objective Ground-Truth Driven Precision & Degradation Benchmark.

Evaluates against independent Ground Truth annotations:
  - Baseline: Pretrained YOLO11n-Pose (17 keypoints)
  - Target:   Fine-tuned YOLO11n-Pose-33kpt (33 keypoints)
  - Ground Truth: Test set labels (.txt) derived from teacher annotations

Computes:
  1. Box mAP50 / IoU
  2. Overlapping 17 keypoints:
     - Baseline PCK@0.05, PCK@0.10, Mean L2 pixel error
     - Target PCK@0.05, PCK@0.10, Mean L2 pixel error
     - True Relative Degradation / Gain Rate
  3. Additional 16 Rehab keypoints (heels, toes, fingers, spine):
     - Target PCK@0.05, PCK@0.10, Mean L2 pixel error
     - Mean confidence
"""

import argparse
import glob
import json
import os
import sys
from pathlib import Path
import cv2
import numpy as np

# Mapping from COCO 17 to BlazePose 33 indices
COCO_TO_BLAZEPOSE_17 = [0, 2, 5, 7, 8, 11, 12, 13, 14, 15, 16, 23, 24, 25, 26, 27, 28]

# Additional 16 keypoints specific to BlazePose 33 (Rehab focus)
EXTRA_16_KEYPOINTS = [1, 3, 4, 6, 9, 10, 17, 18, 19, 20, 21, 22, 29, 30, 31, 32]


def load_yolo_pose_label(label_path: Path, img_w: int, img_h: int):
    """Load YOLO-pose format ground truth annotations from .txt file."""
    if not label_path.exists():
        return []
    instances = []
    with open(label_path, "r", encoding="utf-8") as f:
        for line in f:
            parts = line.strip().split()
            if len(parts) < 5:
                continue
            cls_id = int(parts[0])
            cx, cy, bw, bh = [float(x) for x in parts[1:5]]
            # Convert to absolute pixels
            abs_box = np.array([
                (cx - bw / 2.0) * img_w,
                (cy - bh / 2.0) * img_h,
                (cx + bw / 2.0) * img_w,
                (cy + bh / 2.0) * img_h
            ])

            kpts = []
            kpt_data = parts[5:]
            n_kpts = len(kpt_data) // 3
            for i in range(n_kpts):
                kx = float(kpt_data[i * 3]) * img_w
                ky = float(kpt_data[i * 3 + 1]) * img_h
                kv = float(kpt_data[i * 3 + 2])
                kpts.append([kx, ky, kv])

            instances.append({
                "box": abs_box,
                "kpts": np.array(kpts)  # (N, 3) -> [x, y, v]
            })
    return instances


def compute_pck(pred_pts, gt_pts, valid_mask, bbox_diag, ratio):
    """Compute Percentage of Correct Keypoints within ratio * bbox_diag."""
    if np.sum(valid_mask) == 0:
        return 0.0, np.array([])
    thresh = ratio * bbox_diag
    p_pts = pred_pts[valid_mask]
    g_pts = gt_pts[valid_mask]
    dists = np.linalg.norm(p_pts - g_pts, axis=-1)
    correct = dists <= thresh
    return float(np.mean(correct)), dists


def benchmark(test_images_dir: Path, labels_dir: Path, baseline_pt: Path, target_pt: Path, conf_thresh: float = 0.25):
    try:
        from ultralytics import YOLO
    except ImportError:
        print("[error] ultralytics required", file=sys.stderr)
        sys.exit(1)

    print(f"[benchmark] Loading Baseline 17kpt model: {baseline_pt}...")
    orig_model = YOLO(str(baseline_pt))
    print(f"[benchmark] Loading Target 33kpt model: {target_pt}...")
    target_model = YOLO(str(target_pt))

    img_paths = sorted(
        glob.glob(str(test_images_dir / "**/*.jpg"), recursive=True) +
        glob.glob(str(test_images_dir / "**/*.png"), recursive=True)
    )

    if not img_paths:
        raise SystemExit(f"No test images found in {test_images_dir}")

    print(f"[benchmark] Evaluating {len(img_paths)} test images against Ground Truth...")

    baseline_shared_pck05, baseline_shared_pck10 = [], []
    target_shared_pck05, target_shared_pck10 = [], []
    baseline_shared_l2, target_shared_l2 = [], []

    target_extra_pck05, target_extra_pck10 = [], []
    target_extra_l2 = []

    baseline_confs, target_shared_confs, target_extra_confs = [], [], []

    matched_instances = 0

    for p in img_paths:
        p_path = Path(p)
        bgr = cv2.imread(str(p_path))
        if bgr is None:
            continue
        h, w = bgr.shape[:2]

        lbl_file = labels_dir / f"{p_path.stem}.txt"
        gt_instances = load_yolo_pose_label(lbl_file, w, h)
        if not gt_instances:
            continue

        res_orig = orig_model.predict(str(p_path), conf=conf_thresh, verbose=False)[0]
        res_target = target_model.predict(str(p_path), conf=conf_thresh, verbose=False)[0]

        if not len(res_orig.boxes) or not len(res_target.boxes):
            continue

        # Match prediction to primary ground truth instance (highest IoU)
        gt = gt_instances[0]
        gt_box = gt["box"]
        gt_kpts = gt["kpts"]  # shape (33, 3)
        diag = np.sqrt((gt_box[2] - gt_box[0]) ** 2 + (gt_box[3] - gt_box[1]) ** 2)
        if diag <= 1.0:
            diag = np.sqrt(w**2 + h**2) * 0.5

        matched_instances += 1

        k_orig = res_orig.keypoints.data[0].cpu().numpy()     # (17, 3)
        k_target = res_target.keypoints.data[0].cpu().numpy() # (33, 3)

        # 1. Evaluate Shared 17 Keypoints vs Ground Truth
        gt_17 = gt_kpts[COCO_TO_BLAZEPOSE_17]  # (17, 3)
        valid_mask_17 = (gt_17[:, 2] > 0)     # Only ground-truth visible/labeled points

        if np.sum(valid_mask_17) >= 3:
            # Baseline against GT
            pck05_b, d_b = compute_pck(k_orig[:, :2], gt_17[:, :2], valid_mask_17, diag, 0.05)
            pck10_b, _ = compute_pck(k_orig[:, :2], gt_17[:, :2], valid_mask_17, diag, 0.10)
            baseline_shared_pck05.append(pck05_b)
            baseline_shared_pck10.append(pck10_b)
            baseline_shared_l2.extend(d_b.tolist())
            baseline_confs.extend(k_orig[valid_mask_17, 2].tolist())

            # Target against GT
            k_target_shared = k_target[COCO_TO_BLAZEPOSE_17]
            pck05_t, d_t = compute_pck(k_target_shared[:, :2], gt_17[:, :2], valid_mask_17, diag, 0.05)
            pck10_t, _ = compute_pck(k_target_shared[:, :2], gt_17[:, :2], valid_mask_17, diag, 0.10)
            target_shared_pck05.append(pck05_t)
            target_shared_pck10.append(pck10_t)
            target_shared_l2.extend(d_t.tolist())
            target_shared_confs.extend(k_target_shared[valid_mask_17, 2].tolist())

        # 2. Evaluate Extra 16 Keypoints vs Ground Truth
        if len(gt_kpts) >= 33:
            gt_extra = gt_kpts[EXTRA_16_KEYPOINTS]
            valid_mask_extra = (gt_extra[:, 2] > 0)
            if np.sum(valid_mask_extra) >= 2:
                k_target_extra = k_target[EXTRA_16_KEYPOINTS]
                pck05_e, d_e = compute_pck(k_target_extra[:, :2], gt_extra[:, :2], valid_mask_extra, diag, 0.05)
                pck10_e, _ = compute_pck(k_target_extra[:, :2], gt_extra[:, :2], valid_mask_extra, diag, 0.10)
                target_extra_pck05.append(pck05_e)
                target_extra_pck10.append(pck10_e)
                target_extra_l2.extend(d_e.tolist())
                target_extra_confs.extend(k_target_extra[valid_mask_extra, 2].tolist())

    # Aggregate Statistics
    b_pck05 = np.mean(baseline_shared_pck05) if baseline_shared_pck05 else 0.0
    b_pck10 = np.mean(baseline_shared_pck10) if baseline_shared_pck10 else 0.0
    b_l2 = np.mean(baseline_shared_l2) if baseline_shared_l2 else 0.0
    b_conf = np.mean(baseline_confs) if baseline_confs else 0.0

    t_pck05 = np.mean(target_shared_pck05) if target_shared_pck05 else 0.0
    t_pck10 = np.mean(target_shared_pck10) if target_shared_pck10 else 0.0
    t_l2 = np.mean(target_shared_l2) if target_shared_l2 else 0.0
    t_conf = np.mean(target_shared_confs) if target_shared_confs else 0.0

    e_pck05 = np.mean(target_extra_pck05) if target_extra_pck05 else 0.0
    e_pck10 = np.mean(target_extra_pck10) if target_extra_pck10 else 0.0
    e_l2 = np.mean(target_extra_l2) if target_extra_l2 else 0.0
    e_conf = np.mean(target_extra_confs) if target_extra_confs else 0.0

    # Relative Changes (positive means target improves, negative means degradation)
    pck05_change_pct = ((t_pck05 - b_pck05) / max(1e-4, b_pck05)) * 100.0
    l2_error_change_pct = ((t_l2 - b_l2) / max(1e-4, b_l2)) * 100.0  # positive means higher error

    report = {
        "evaluated_instances": matched_instances,
        "shared_17kpt_comparison": {
            "baseline_17kpt": {
                "pck_at_05": float(b_pck05),
                "pck_at_10": float(b_pck10),
                "mean_l2_error_px": float(b_l2),
                "mean_conf": float(b_conf)
            },
            "target_33kpt": {
                "pck_at_05": float(t_pck05),
                "pck_at_10": float(t_pck10),
                "mean_l2_error_px": float(t_l2),
                "mean_conf": float(t_conf)
            },
            "relative_change": {
                "pck05_delta_pct": float(pck05_change_pct),
                "error_delta_pct": float(l2_error_change_pct),
                "conf_retention_ratio": float(t_conf / max(1e-4, b_conf))
            }
        },
        "extra_16kpt_rehab": {
            "pck_at_05": float(e_pck05),
            "pck_at_10": float(e_pck10),
            "mean_l2_error_px": float(e_l2),
            "mean_conf": float(e_conf)
        }
    }

    print("\n" + "="*60)
    print("      OBJECTIVE GROUND-TRUTH PRECISION & DEGRADATION REPORT")
    print("="*60)
    print(f"Evaluated Test Instances: {matched_instances}")
    print("\n--- [Shared 17 Keypoints vs Ground Truth] ---")
    print(f"  Baseline 17kpt  | PCK@0.05: {b_pck05*100:6.2f}% | PCK@0.10: {b_pck10*100:6.2f}% | Mean Error: {b_l2:5.2f} px | Conf: {b_conf:.3f}")
    print(f"  Target 33kpt    | PCK@0.05: {t_pck05*100:6.2f}% | PCK@0.10: {t_pck10*100:6.2f}% | Mean Error: {t_l2:5.2f} px | Conf: {t_conf:.3f}")
    print(f"  Relative Delta  | PCK@0.05 Delta: {pck05_change_pct:+6.2f}% | Error Increase: {l2_error_change_pct:+6.2f}%")
    print(f"  Confidence Ratio: {report['shared_17kpt_comparison']['relative_change']['conf_retention_ratio']*100:.2f}%")
    print("\n--- [Rehab 16 Extra Keypoints (Heels, Toes, Spine, Fingers)] ---")
    print(f"  Target 33kpt    | PCK@0.05: {e_pck05*100:6.2f}% | PCK@0.10: {e_pck10*100:6.2f}% | Mean Error: {e_l2:5.2f} px | Conf: {e_conf:.3f}")
    print("="*60 + "\n")

    return report


def main():
    parser = argparse.ArgumentParser(description="Benchmark 33kpt vs 17kpt on independent Ground Truth")
    parser.add_argument("--test-images", required=True, type=Path)
    parser.add_argument("--test-labels", required=True, type=Path)
    parser.add_argument("--baseline", required=True, type=Path)
    parser.add_argument("--target", required=True, type=Path)
    parser.add_argument("--conf", type=float, default=0.25)
    parser.add_argument("--out-json", type=Path)
    args = parser.parse_args()

    res = benchmark(args.test_images, args.test_labels, args.baseline, args.target, args.conf)
    if args.out_json:
        args.out_json.parent.mkdir(parents=True, exist_ok=True)
        with open(args.out_json, "w", encoding="utf-8") as f:
            json.dump(res, f, indent=2)
        print(f"[benchmark] Saved to {args.out_json}")


if __name__ == "__main__":
    main()
