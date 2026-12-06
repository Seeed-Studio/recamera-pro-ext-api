#!/usr/bin/env python3
"""
export_fused_head_33kpt.py -- Append Fused Postprocess Decode Head to YOLO11n 33-kpt Pose ONNX.

Input:  yolo11n_pose_33kpt_rawhead_640.onnx (9 leaf Conv outputs: 3 box + 3 cls + 3 kpt)
Output: yolo11n_pose_33kpt_fused_640.onnx (1 single tensor output: [1, 104, 8400])

Output Contract:
  - Shape: [1, 104, 8400]
  - Channel 0..3:  cx, cy, w, h in model input space (pixels, float32)
  - Channel 4:     person detection probability in [0.0, 1.0] (float32)
  - Channel 5..103: 33 keypoints [x_j, y_j, conf_j], x, y in pixels, conf in [0.0, 1.0]
"""

import argparse
from pathlib import Path
import numpy as np
import onnx
from onnx import helper, TensorProto
import torch
import torch.nn as nn
import torch.nn.functional as F


class FusedPoseDecodeModule(nn.Module):
    def __init__(self, reg_max: int = 16, num_kpt: int = 33):
        super().__init__()
        self.reg_max = reg_max
        self.num_kpt = num_kpt
        # DFL projection weights: [0, 1, 2, ..., 15]
        proj = torch.arange(reg_max, dtype=torch.float32).reshape(1, 1, reg_max, 1)
        self.register_buffer("proj", proj)

    def forward(
        self,
        box_p3: torch.Tensor,
        cls_p3: torch.Tensor,
        kpt_p3: torch.Tensor,
        box_p4: torch.Tensor,
        cls_p4: torch.Tensor,
        kpt_p4: torch.Tensor,
        box_p5: torch.Tensor,
        cls_p5: torch.Tensor,
        kpt_p5: torch.Tensor,
    ) -> torch.Tensor:
        levels = [
            (box_p3, cls_p3, kpt_p3, 8),
            (box_p4, cls_p4, kpt_p4, 16),
            (box_p5, cls_p5, kpt_p5, 32),
        ]
        all_outputs = []

        for box, cls, kpt, stride in levels:
            bs, _, h, w = box.shape
            num_anchors = h * w

            # 1. Bounding Box DFL decode
            # box: [bs, 64, h, w] -> [bs, 4, 16, num_anchors]
            b_reshaped = box.view(bs, 4, self.reg_max, num_anchors)
            b_soft = F.softmax(b_reshaped, dim=2)
            dist = (b_soft * self.proj).sum(dim=2)  # [bs, 4, num_anchors] (l, t, r, b)

            # Static Grid generation
            yv, xv = torch.meshgrid(
                torch.arange(h, dtype=torch.float32, device=box.device),
                torch.arange(w, dtype=torch.float32, device=box.device),
                indexing="ij",
            )
            gx = xv.reshape(1, 1, num_anchors)
            gy = yv.reshape(1, 1, num_anchors)

            l = dist[:, 0:1, :]
            t = dist[:, 1:2, :]
            r = dist[:, 2:3, :]
            b = dist[:, 3:4, :]

            # cx = (gx + 0.5 + (r - l) * 0.5) * stride
            # cy = (gy + 0.5 + (b - t) * 0.5) * stride
            # bw = (r + l) * stride
            # bh = (b + t) * stride
            cx = (gx + 0.5 + (r - l) * 0.5) * float(stride)
            cy = (gy + 0.5 + (b - t) * 0.5) * float(stride)
            bw = (r + l) * float(stride)
            bh = (b + t) * float(stride)
            dbox = torch.cat([cx, cy, bw, bh], dim=1)  # [bs, 4, num_anchors]

            # 2. Cls score (sigmoid)
            score = torch.sigmoid(cls.view(bs, 1, num_anchors))  # [bs, 1, num_anchors]

            # 3. Keypoints decode
            # kpt: [bs, 99, h, w] -> [bs, 33, 3, num_anchors]
            k_reshaped = kpt.view(bs, self.num_kpt, 3, num_anchors)
            kx = (k_reshaped[:, :, 0:1, :] * 2.0 + gx.unsqueeze(1)) * float(stride)
            ky = (k_reshaped[:, :, 1:2, :] * 2.0 + gy.unsqueeze(1)) * float(stride)
            kc = torch.sigmoid(k_reshaped[:, :, 2:3, :])
            dkpt = torch.cat([kx, ky, kc], dim=2).view(bs, self.num_kpt * 3, num_anchors)

            # Concatenate features for current stride: [bs, 104, num_anchors]
            level_out = torch.cat([dbox, score, dkpt], dim=1)
            all_outputs.append(level_out)

        # Concatenate across all 3 strides: [bs, 104, 6400 + 1600 + 400] = [bs, 104, 8400]
        fused = torch.cat(all_outputs, dim=2)
        return fused


def build_and_merge(
    rawhead_onnx_path: Path,
    out_fused_onnx_path: Path,
    temp_dir: Path,
):
    temp_dir.mkdir(parents=True, exist_ok=True)
    head_onnx_path = temp_dir / "temp_decode_head.onnx"

    print(f"[1/4] Loading rawhead ONNX from {rawhead_onnx_path}...")
    raw_model = onnx.load(str(rawhead_onnx_path))

    # Match rawhead outputs to scale & branch
    outputs_by_scale = {}
    for out in raw_model.graph.output:
        dims = [d.dim_value for d in out.type.tensor_type.shape.dim]
        # [1, C, H, W]
        c, h, w = dims[1], dims[2], dims[3]
        outputs_by_scale.setdefault(h, {})
        if c == 64:
            outputs_by_scale[h]["box"] = out.name
        elif c == 1:
            outputs_by_scale[h]["cls"] = out.name
        elif c == 99:
            outputs_by_scale[h]["kpt"] = out.name
        else:
            raise ValueError(f"Unexpected output channel {c} in {out.name}")

    # Ensure sorted by scale descending: 80 (stride 8), 40 (stride 16), 20 (stride 32)
    scales = sorted(outputs_by_scale.keys(), reverse=True)
    assert scales == [80, 40, 20], f"Expected scales [80, 40, 20], got {scales}"

    ordered_raw_outputs = [
        outputs_by_scale[80]["box"],
        outputs_by_scale[80]["cls"],
        outputs_by_scale[80]["kpt"],
        outputs_by_scale[40]["box"],
        outputs_by_scale[40]["cls"],
        outputs_by_scale[40]["kpt"],
        outputs_by_scale[20]["box"],
        outputs_by_scale[20]["cls"],
        outputs_by_scale[20]["kpt"],
    ]

    print("[2/4] Tracing and exporting PyTorch FusedPoseDecodeModule...")
    module = FusedPoseDecodeModule(reg_max=16, num_kpt=33).eval()

    dummy_inputs = (
        torch.zeros((1, 64, 80, 80), dtype=torch.float32),
        torch.zeros((1, 1, 80, 80), dtype=torch.float32),
        torch.zeros((1, 99, 80, 80), dtype=torch.float32),
        torch.zeros((1, 64, 40, 40), dtype=torch.float32),
        torch.zeros((1, 1, 40, 40), dtype=torch.float32),
        torch.zeros((1, 99, 40, 40), dtype=torch.float32),
        torch.zeros((1, 64, 20, 20), dtype=torch.float32),
        torch.zeros((1, 1, 20, 20), dtype=torch.float32),
        torch.zeros((1, 99, 20, 20), dtype=torch.float32),
    )

    input_names = [f"head_in_{i}" for i in range(9)]
    output_names = ["output0"]

    torch.onnx.export(
        module,
        dummy_inputs,
        str(head_onnx_path),
        input_names=input_names,
        output_names=output_names,
        opset_version=12,
        do_constant_folding=True,
    )
    print(f"  Head exported to {head_onnx_path}")

    print("[3/4] Merging rawhead backbone and decode head graphs...")
    head_model = onnx.load(str(head_onnx_path))

    # Rename head inputs to connect directly to rawhead outputs
    mapping = {input_names[i]: ordered_raw_outputs[i] for i in range(9)}

    for node in head_model.graph.node:
        for i, in_name in enumerate(node.input):
            if in_name in mapping:
                node.input[i] = mapping[in_name]

    # Combine nodes and initializers
    merged_nodes = list(raw_model.graph.node) + list(head_model.graph.node)
    merged_inits = list(raw_model.graph.initializer) + list(head_model.graph.initializer)

    # Output is now head_model's output0
    merged_graph = helper.make_graph(
        nodes=merged_nodes,
        name="yolo11n_pose_33kpt_fused",
        inputs=raw_model.graph.input,
        outputs=head_model.graph.output,
        initializer=merged_inits,
    )

    merged_model = helper.make_model(
        merged_graph,
        producer_name="antigravity_rehab_fused_exporter",
        opset_imports=raw_model.opset_import,
        ir_version=raw_model.ir_version,
    )

    onnx.checker.check_model(merged_model)
    onnx.save(merged_model, str(out_fused_onnx_path))
    print(f"[4/4] Successfully written fused model to {out_fused_onnx_path}")


def main():
    parser = argparse.ArgumentParser(description="Export Fused Head YOLO11 Pose ONNX")
    parser.add_argument(
        "--rawhead",
        type=Path,
        default=Path("/home/harvest/project/recamera/recamera_pro/examples/13-rehab-posture-analysis/models/yolo11n_pose_33kpt_rawhead_640.onnx"),
        help="Path to rawhead ONNX",
    )
    parser.add_argument(
        "--out",
        type=Path,
        default=Path("/home/harvest/project/recamera/recamera_pro/examples/13-rehab-posture-analysis/models/yolo11n_pose_33kpt_fused_640.onnx"),
        help="Path to save fused ONNX",
    )
    args = parser.parse_args()

    temp_dir = args.out.parent / "temp_fused_build"
    build_and_merge(args.rawhead, args.out, temp_dir)


if __name__ == "__main__":
    main()
