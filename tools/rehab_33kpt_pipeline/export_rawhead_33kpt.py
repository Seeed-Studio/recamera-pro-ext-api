#!/usr/bin/env python3
"""
export_rawhead_33kpt.py -- Export YOLO11-Pose to ONNX and cut graph at the raw multi-branch head.

Designed for edge NPU deployment (RV1126B / SG2002):
Ultralytics' default pose export concatenates and decodes the head into a single tensor,
which breaks under INT8 quantization due to wide dynamic range discrepancy.
This script extracts the 9 leaf Conv outputs (3 strides x {box: 64ch, cls: 1ch, kpt: K*3 ch}).
"""
import argparse
import os
import re
from pathlib import Path
import onnx


def find_leaf_convs(model: onnx.ModelProto, kpt_channels: int):
    """Return the 9 head leaf-Conv output tensor names, grouped by channel count."""
    init = {i.name: i for i in model.graph.initializer}

    def out_ch(node):
        w = init.get(node.input[1]) if len(node.input) > 1 else None
        return w.dims[0] if w is not None else None

    # Matches /cv[234].[012].2/Conv_output_0
    leaf_re = re.compile(r"/cv[234]\.[012]\.2/Conv_output_0$")
    box, cls, kpt = [], [], []

    for n in model.graph.node:
        if n.op_type != "Conv":
            continue
        outt = n.output[0]
        if not leaf_re.search(outt):
            continue
        oc = out_ch(n)
        if oc == 64:
            box.append(outt)
        elif oc == kpt_channels:
            kpt.append(outt)
        elif oc == 1:
            cls.append(outt)

    return box, cls, kpt


def export_rawhead(weights_path: Path, out_onnx_path: Path, imgsz: int = 640, kpt_count: int = 33):
    from ultralytics import YOLO

    kpt_channels = kpt_count * 3
    print(f"[export] Loading {weights_path} with {kpt_count} keypoints ({kpt_channels} channels)...")
    model = YOLO(str(weights_path))

    temp_onnx = out_onnx_path.parent / "temp_full_export.onnx"
    temp_onnx.parent.mkdir(parents=True, exist_ok=True)

    print(f"[export] Exporting intermediate ONNX (opset=12, imgsz={imgsz})...")
    model.export(format="onnx", opset=12, imgsz=imgsz, dynamic=False, simplify=True)

    # Ultralytics exports to same folder as pt
    default_exported = weights_path.with_suffix(".onnx")
    if default_exported.exists() and default_exported != temp_onnx:
        default_exported.rename(temp_onnx)

    print(f"[export] Parsing graph to extract leaf convs...")
    m = onnx.load(str(temp_onnx))
    box, cls, kpt = find_leaf_convs(m, kpt_channels)

    if len(box) != 3 or len(cls) != 3 or len(kpt) != 3:
        raise RuntimeError(
            f"Expected 3 strides of box/cls/kpt, found: box={len(box)}, cls={len(cls)}, kpt={len(kpt)} (expected kpt_ch={kpt_channels})"
        )

    # Sort outputs stride-ascending: P3 (stride 8), P4 (stride 16), P5 (stride 32)
    def by_stride(names):
        return sorted(names, key=lambda s: int(re.search(r"\.([012])\.", s).group(1)))

    leaf_outputs = by_stride(box) + by_stride(cls) + by_stride(kpt)
    print(f"[export] Identified 9 leaf outputs:")
    for name in leaf_outputs:
        print(f"  - {name}")

    # Extract subgraph
    onnx.utils.extract_model(
        str(temp_onnx),
        str(out_onnx_path),
        input_names=[m.graph.input[0].name],
        output_names=leaf_outputs,
    )

    if temp_onnx.exists():
        temp_onnx.unlink()

    print(f"[export] SUCCESS: Rawhead ONNX written to {out_onnx_path}")


def main():
    parser = argparse.ArgumentParser(description="Export YOLO11-Pose to Rawhead ONNX")
    parser.add_argument("--weights", required=True, type=Path, help="Path to best.pt")
    parser.add_argument("--out", required=True, type=Path, help="Target rawhead .onnx path")
    parser.add_argument("--imgsz", type=int, default=640, help="Input resolution (640 or 320)")
    parser.add_argument("--kpt-count", type=int, default=33, help="Keypoint count (default 33)")
    args = parser.parse_args()

    export_rawhead(args.weights, args.out, args.imgsz, args.kpt_count)


if __name__ == "__main__":
    main()
