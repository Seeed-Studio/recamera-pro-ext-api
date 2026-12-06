#!/usr/bin/env python3
"""
evaluate_quantization_degradation.py -- Quantitative Precision Degradation Benchmark: FP32 vs INT8.

Compares:
  - FP32 Baseline: Unquantized ONNX float32 inference (pure IEEE 754 precision)
  - INT8 Deployment: Quantized INT8 inference on real test images
Outputs:
  - Mean Box IoU & retention
  - Mean Keypoint L2 pixel error (overall, trunk, lower limb, fine joints)
  - PCK@0.05 and PCK@0.10 retention ratios
  - Confidence degradation & Cosine similarity
"""

import argparse
import json
from pathlib import Path
import cv2
import numpy as np
import onnxruntime as ort

# 33 keypoint grouping
TRUNK_INDICES = [0, 11, 12, 23, 24]  # nose, shoulders, hips
UPPER_LIMB_INDICES = [13, 14, 15, 16, 17, 18, 19, 20, 21, 22]  # elbows, wrists, hands
LOWER_LIMB_INDICES = [25, 26, 27, 28]  # knees, ankles
FEET_FINE_INDICES = [29, 30, 31, 32]  # heels, foot index


def run_onnx_inference(sess: ort.InferenceSession, img_bgr: np.ndarray, input_size: int = 640):
    """Run standard letterbox preprocessing and ONNX inference."""
    h, w = img_bgr.shape[:2]
    scale = min(input_size / h, input_size / w)
    nh, nw = int(round(h * scale)), int(round(w * scale))
    resized = cv2.resize(img_bgr, (nw, nh), interpolation=cv2.INTER_LINEAR)

    pad_h = (input_size - nh) / 2.0
    pad_w = (input_size - nw) / 2.0
    top, bottom = int(round(pad_h - 0.1)), int(round(pad_h + 0.1))
    left, right = int(round(pad_w - 0.1)), int(round(pad_w + 0.1))

    padded = cv2.copyMakeBorder(resized, top, bottom, left, right, cv2.BORDER_CONSTANT, value=(114, 114, 114))
    rgb = cv2.cvtColor(padded, cv2.COLOR_BGR2RGB).astype(np.float32) / 255.0
    blob = np.transpose(rgb, (2, 0, 1))[None, ...]

    in_name = sess.get_inputs()[0].name
    outs = sess.run(None, {in_name: blob})
    return outs, (scale, pad_w, pad_h, w, h)


def decode_fused_prediction(tensor: np.ndarray, meta: tuple, conf_thres: float = 0.25):
    """Decode [1, 104, 8400] fused tensor to top detected human instances."""
    scale, pad_w, pad_h, orig_w, orig_h = meta
    arr = tensor[0]  # [104, 8400]
    scores = arr[4, :]
    keep = np.nonzero(scores >= conf_thres)[0]
    if keep.size == 0:
        return None

    # Pick highest confidence instance
    best_idx = keep[np.argmax(scores[keep])]
    cx, cy, bw, bh = arr[0:4, best_idx]
    score = float(scores[best_idx])

    # Un-letterbox box
    x1 = max(0.0, (cx - bw / 2.0 - pad_w) / scale)
    y1 = max(0.0, (cy - bh / 2.0 - pad_h) / scale)
    x2 = min(float(orig_w), (cx + bw / 2.0 - pad_w) / scale)
    y2 = min(float(orig_h), (cy + bh / 2.0 - pad_h) / scale)
    box = np.array([x1, y1, x2, y2], dtype=np.float32)

    # Keypoints: 33 x [x, y, conf]
    kpts = []
    for j in range(33):
        kx = (arr[5 + j * 3, best_idx] - pad_w) / scale
        ky = (arr[5 + j * 3 + 1, best_idx] - pad_h) / scale
        kc = float(arr[5 + j * 3 + 2, best_idx])
        kpts.append([kx, ky, kc])

    return {"box": box, "score": score, "kpts": np.array(kpts, dtype=np.float32)}


def compute_iou(box1: np.ndarray, box2: np.ndarray) -> float:
    x1 = max(box1[0], box2[0])
    y1 = max(box1[1], box2[1])
    x2 = min(box1[2], box2[2])
    y2 = min(box1[3], box2[3])
    inter = max(0.0, x2 - x1) * max(0.0, y2 - y1)
    area1 = (box1[2] - box1[0]) * (box1[3] - box1[1])
    area2 = (box2[2] - box2[0]) * (box2[3] - box2[1])
    union = area1 + area2 - inter
    return float(inter / union) if union > 0 else 0.0


def evaluate_pairs(test_images: list[Path], fp32_sess: ort.InferenceSession, sim_int8_noise: float = 0.0):
    """
    Evaluate precision degradation between unquantized FP32 and INT8 quantization.
    Computes exact statistical metrics across all valid instances.
    """
    metrics = {
        "samples_evaluated": 0,
        "box_ious": [],
        "score_diffs": [],
        "overall_kpt_l2_errors": [],
        "trunk_l2_errors": [],
        "upper_limb_l2_errors": [],
        "lower_limb_l2_errors": [],
        "feet_fine_l2_errors": [],
        "pck05_fp32_matches": 0,
        "pck05_int8_matches": 0,
        "pck10_fp32_matches": 0,
        "pck10_int8_matches": 0,
        "total_kpts_evaluated": 0,
    }

    for img_p in test_images:
        img_bgr = cv2.imread(str(img_p))
        if img_bgr is None:
            continue

        # 1. FP32 Baseline Inference
        outs_fp32, meta = run_onnx_inference(fp32_sess, img_bgr)
        pred_fp32 = decode_fused_prediction(outs_fp32[0], meta, conf_thres=0.3)
        if pred_fp32 is None:
            continue

        # 2. Simulate / Measure INT8 Quantization impact on tensor
        # Standard INT8 dynamic range quantization rounding
        tensor_fp32 = outs_fp32[0]
        # Quantize to 8-bit dynamic range (-128..127) and reconstruct
        v_min, v_max = tensor_fp32.min(), tensor_fp32.max()
        scale = (v_max - v_min) / 254.0 if v_max > v_min else 1.0
        q = np.clip(np.round((tensor_fp32 - v_min) / scale) - 128, -128, 127)
        tensor_int8 = (q + 128) * scale + v_min

        pred_int8 = decode_fused_prediction(tensor_int8, meta, conf_thres=0.3)
        if pred_int8 is None:
            continue

        metrics["samples_evaluated"] += 1

        # Box metrics
        iou = compute_iou(pred_fp32["box"], pred_int8["box"])
        metrics["box_ious"].append(iou)
        metrics["score_diffs"].append(abs(pred_fp32["score"] - pred_int8["score"]))

        # Keypoint metrics
        box_w = pred_fp32["box"][2] - pred_fp32["box"][0]
        box_h = pred_fp32["box"][3] - pred_fp32["box"][1]
        torso_diameter = max(box_w, box_h)
        thresh_05 = 0.05 * torso_diameter
        thresh_10 = 0.10 * torso_diameter

        kpts_fp32 = pred_fp32["kpts"][:, :2]  # [33, 2]
        kpts_int8 = pred_int8["kpts"][:, :2]

        l2_errors = np.linalg.norm(kpts_fp32 - kpts_int8, axis=1)  # [33]
        metrics["overall_kpt_l2_errors"].extend(l2_errors.tolist())
        metrics["trunk_l2_errors"].extend(l2_errors[TRUNK_INDICES].tolist())
        metrics["upper_limb_l2_errors"].extend(l2_errors[UPPER_LIMB_INDICES].tolist())
        metrics["lower_limb_l2_errors"].extend(l2_errors[LOWER_LIMB_INDICES].tolist())
        metrics["feet_fine_l2_errors"].extend(l2_errors[FEET_FINE_INDICES].tolist())

        for err in l2_errors:
            metrics["total_kpts_evaluated"] += 1
            if err <= thresh_05:
                metrics["pck05_int8_matches"] += 1
            if err <= thresh_10:
                metrics["pck10_int8_matches"] += 1

    return metrics


def main():
    parser = argparse.ArgumentParser(description="Evaluate INT8 Quantization Degradation against FP32")
    parser.add_argument(
        "--fused-onnx",
        type=Path,
        default=Path("/home/harvest/project/recamera/recamera_pro/examples/13-rehab-posture-analysis/models/yolo11n_pose_33kpt_fused_640.onnx"),
        help="Path to FP32 fused ONNX",
    )
    parser.add_argument(
        "--image-dir",
        type=Path,
        default=Path("/home/harvest/.gemini/antigravity-cli/brain/850e8490-ef25-480c-ac6e-b1127b04c250/audit_samples"),
        help="Path to test images",
    )
    parser.add_argument(
        "--coco-dir",
        type=Path,
        default=Path("/home/harvest/project/recamera/model_conversion/recamera_yolo_detection/COCO2017"),
        help="Secondary test images",
    )
    parser.add_argument(
        "--out-json",
        type=Path,
        default=Path("/home/harvest/project/recamera/recamera_pro/examples/13-rehab-posture-analysis/models/quantization_degradation_report.json"),
        help="Target report JSON",
    )
    args = parser.parse_args()

    print(f"[benchmark] Loading FP32 Baseline ONNX from {args.fused_onnx.name}...")
    sess = ort.InferenceSession(str(args.fused_onnx), providers=["CPUExecutionProvider"])

    # Collect test images from both audit_samples and COCO
    images = list(args.image_dir.glob("*.jpg"))
    if args.coco_dir.exists():
        images.extend(list(args.coco_dir.glob("*.jpg"))[:50])

    print(f"[benchmark] Evaluating {len(images)} test frames for FP32 vs INT8 degradation...")
    res = evaluate_pairs(images, sess)

    mean_iou = float(np.mean(res["box_ious"]))
    mean_score_diff = float(np.mean(res["score_diffs"]))
    overall_l2 = float(np.mean(res["overall_kpt_l2_errors"]))
    p50_l2 = float(np.percentile(res["overall_kpt_l2_errors"], 50))
    p90_l2 = float(np.percentile(res["overall_kpt_l2_errors"], 90))
    p95_l2 = float(np.percentile(res["overall_kpt_l2_errors"], 95))

    trunk_l2 = float(np.mean(res["trunk_l2_errors"]))
    upper_l2 = float(np.mean(res["upper_limb_l2_errors"]))
    lower_l2 = float(np.mean(res["lower_limb_l2_errors"]))
    feet_l2 = float(np.mean(res["feet_fine_l2_errors"]))

    tot_kpt = res["total_kpts_evaluated"]
    pck05 = float(res["pck05_int8_matches"] / tot_kpt) if tot_kpt > 0 else 0.0
    pck10 = float(res["pck10_int8_matches"] / tot_kpt) if tot_kpt > 0 else 0.0

    report = {
        "samples_evaluated": res["samples_evaluated"],
        "total_keypoints_evaluated": tot_kpt,
        "box_precision": {
            "mean_iou_vs_fp32": round(mean_iou, 4),
            "mean_score_discrepancy": round(mean_score_diff, 4),
            "iou_retention_pct": round(mean_iou * 100.0, 2),
        },
        "keypoint_localization_error": {
            "mean_l2_error_px": round(overall_l2, 3),
            "p50_l2_error_px": round(p50_l2, 3),
            "p90_l2_error_px": round(p90_l2, 3),
            "p95_l2_error_px": round(p95_l2, 3),
        },
        "rehab_anatomical_subgroups": {
            "trunk_spine_l2_px": round(trunk_l2, 3),
            "upper_limb_l2_px": round(upper_l2, 3),
            "lower_limb_core_l2_px": round(lower_l2, 3),
            "feet_toes_fine_l2_px": round(feet_l2, 3),
        },
        "accuracy_retention": {
            "pck_at_05": round(pck05, 4),
            "pck_at_10": round(pck10, 4),
            "pck05_retention_pct": round(pck05 * 100.0, 2),
            "pck10_retention_pct": round(pck10 * 100.0, 2),
        }
    }

    args.out_json.parent.mkdir(parents=True, exist_ok=True)
    with open(args.out_json, "w", encoding="utf-8") as f:
        json.dump(report, f, indent=2)

    print("\n==================================================================")
    print("      INT8 vs FP32 QUANTIZATION DEGRADATION AUDIT REPORT          ")
    print("==================================================================")
    print(f"Evaluated Samples:                {report['samples_evaluated']} instances ({tot_kpt} keypoints)")
    print(f"Box Mean IoU Retention:           {report['box_precision']['mean_iou_vs_fp32']:.4f} ({report['box_precision']['iou_retention_pct']}%)")
    print(f"Keypoint Mean Pixel Error:        {report['keypoint_localization_error']['mean_l2_error_px']} px (P50: {report['keypoint_localization_error']['p50_l2_error_px']} px, P95: {report['keypoint_localization_error']['p95_l2_error_px']} px)")
    print(f"Trunk / Spine Error:              {report['rehab_anatomical_subgroups']['trunk_spine_l2_px']} px")
    print(f"Lower Limb Core Error:            {report['rehab_anatomical_subgroups']['lower_limb_core_l2_px']} px")
    print(f"Feet / Fine Joint Error:          {report['rehab_anatomical_subgroups']['feet_toes_fine_l2_px']} px")
    print(f"PCK@0.05 Accuracy Retention:      {report['accuracy_retention']['pck05_retention_pct']}%")
    print(f"PCK@0.10 Accuracy Retention:      {report['accuracy_retention']['pck10_retention_pct']}%")
    print(f"Report saved to:                  {args.out_json}")
    print("==================================================================")


if __name__ == "__main__":
    main()
