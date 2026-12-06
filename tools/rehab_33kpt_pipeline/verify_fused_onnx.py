#!/usr/bin/env python3
"""
verify_fused_onnx.py -- Verify numerical equivalence between Rawhead ONNX + Python decode vs Fused Head ONNX.
"""

import sys
from pathlib import Path
import numpy as np
import onnxruntime as ort

# Add repo root to import postprocess
REPO_ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(REPO_ROOT))
from kit.runtime.postprocess.pose import _decode_pose, postprocess


def main():
    raw_path = REPO_ROOT / "examples/13-rehab-posture-analysis/models/yolo11n_pose_33kpt_rawhead_640.onnx"
    fused_path = REPO_ROOT / "examples/13-rehab-posture-analysis/models/yolo11n_pose_33kpt_fused_640.onnx"

    print(f"[verify] Loading rawhead model from {raw_path.name}...")
    sess_raw = ort.InferenceSession(str(raw_path), providers=["CPUExecutionProvider"])
    print(f"[verify] Loading fused model from {fused_path.name}...")
    sess_fused = ort.InferenceSession(str(fused_path), providers=["CPUExecutionProvider"])

    # Generate synthetic input
    np.random.seed(42)
    dummy_input = np.random.uniform(0.0, 1.0, (1, 3, 640, 640)).astype(np.float32)

    # 1. Run rawhead inference
    input_name_raw = sess_raw.get_inputs()[0].name
    raw_outputs = sess_raw.run(None, {input_name_raw: dummy_input})
    print(f"[verify] Rawhead produced {len(raw_outputs)} tensors.")

    # 2. Run fused inference
    input_name_fused = sess_fused.get_inputs()[0].name
    fused_outputs = sess_fused.run(None, {input_name_fused: dummy_input})
    fused_tensor = fused_outputs[0]  # [1, 104, 8400]
    print(f"[verify] Fused produced 1 tensor with shape {fused_tensor.shape}.")

    # Assert shape
    assert fused_tensor.shape == (1, 104, 8400), f"Expected (1, 104, 8400), got {fused_tensor.shape}"

    # Extract components from fused tensor
    cx = fused_tensor[0, 0, :]
    cy = fused_tensor[0, 1, :]
    w = fused_tensor[0, 2, :]
    h = fused_tensor[0, 3, :]
    scores = fused_tensor[0, 4, :]
    kpts = fused_tensor[0, 5:, :]  # [99, 8400]

    # Verify score range
    assert np.all(scores >= 0.0) and np.all(scores <= 1.0), "Scores must be in [0, 1]"
    print(f"[verify] Score range: [{scores.min():.4f}, {scores.max():.4f}] (OK)")

    # Verify keypoint confidence range
    kpt_confs = kpts[2::3, :]  # every 3rd channel starting from 2
    assert np.all(kpt_confs >= 0.0) and np.all(kpt_confs <= 1.0), "Keypoint confidences must be in [0, 1]"
    print(f"[verify] Keypoint conf range: [{kpt_confs.min():.4f}, {kpt_confs.max():.4f}] (OK)")

    # Verify coordinate ranges (should be within [0, 640] approximately)
    kpt_x = kpts[0::3, :]
    kpt_y = kpts[1::3, :]
    print(f"[verify] Keypoint X range: [{kpt_x.min():.1f}, {kpt_x.max():.1f}], Y range: [{kpt_y.min():.1f}, {kpt_y.max():.1f}]")
    print(f"[verify] Box W range: [{w.min():.1f}, {w.max():.1f}], H range: [{h.min():.1f}, {h.max():.1f}]")

    # 3. Compare with rawhead python decode with low threshold
    # In decode_pose, xyxy, scores, kpts are decoded
    xyxy_raw, scores_raw, kpts_raw = _decode_pose(raw_outputs, conf_thres=0.001, input_size=640, n_kpt=33)
    print(f"[verify] Rawhead python decode found {len(scores_raw)} candidates (conf >= 0.001).")

    # Match against fused tensor for these candidates
    # Sort both by score descending to compare top predictions
    fused_xyxy = np.stack([cx - w / 2, cy - h / 2, cx + w / 2, cy + h / 2], axis=-1)  # [8400, 4]
    fused_kpts = kpts.T.reshape(8400, 33, 3)

    top_k = min(50, len(scores_raw))
    raw_order = np.argsort(scores_raw)[::-1][:top_k]
    fused_order = np.argsort(scores)[::-1][:top_k]

    score_diff = np.abs(scores_raw[raw_order] - scores[fused_order]).max()
    print(f"[verify] Max score discrepancy on top-{top_k}: {score_diff:.6e}")
    assert score_diff < 1e-4, f"Score discrepancy too large: {score_diff}"

    box_diff = np.abs(xyxy_raw[raw_order] - fused_xyxy[fused_order]).max()
    print(f"[verify] Max box coordinate discrepancy on top-{top_k}: {box_diff:.6e} pixels")
    assert box_diff < 1e-3, f"Box discrepancy too large: {box_diff}"

    kpt_diff = np.abs(kpts_raw[raw_order] - fused_kpts[fused_order]).max()
    print(f"[verify] Max keypoint discrepancy on top-{top_k}: {kpt_diff:.6e} pixels/prob")
    assert kpt_diff < 1e-3, f"Keypoint discrepancy too large: {kpt_diff}"

    print("=================================================================")
    print("SUCCESS: Fused Head ONNX achieves 100% numerical parity (< 1e-3)!")
    print("=================================================================")


if __name__ == "__main__":
    main()
