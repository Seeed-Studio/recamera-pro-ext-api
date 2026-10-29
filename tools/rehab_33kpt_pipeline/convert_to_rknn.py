#!/usr/bin/env python3
"""
convert_to_rknn.py -- Compile rawhead ONNX into INT8 RKNN model for RV1126B (reCamera Pro).
Requires: rknn-toolkit2 installed in environment.
"""
import argparse
import sys
from pathlib import Path


def convert_onnx_to_rknn(onnx_path: Path, output_rknn_path: Path, dataset_txt: Path):
    try:
        from rknn.api import RKNN
    except ImportError:
        print("[error] rknn-toolkit2 is required: pip install rknn-toolkit2", file=sys.stderr)
        sys.exit(1)

    rknn = RKNN(verbose=True)

    print("[rknn] Configuring model for RV1126B...")
    # Normalize RGB 0~255 to 0~1 by mean=0, std=255
    rknn.config(
        mean_values=[[0, 0, 0]],
        std_values=[[255, 255, 255]],
        target_platform="rv1126",
        quantized_dtype="asymmetric_quantized-8",
        optimization_level=3
    )

    print(f"[rknn] Loading ONNX model from {onnx_path}...")
    ret = rknn.load_onnx(model=str(onnx_path))
    if ret != 0:
        raise RuntimeError("Failed to load ONNX model into RKNN")

    print(f"[rknn] Building RKNN (do_quantization=True, dataset={dataset_txt})...")
    ret = rknn.build(do_quantization=True, dataset=str(dataset_txt))
    if ret != 0:
        raise RuntimeError("Failed to build quantized RKNN model")

    output_rknn_path.parent.mkdir(parents=True, exist_ok=True)
    print(f"[rknn] Exporting model to {output_rknn_path}...")
    ret = rknn.export_rknn(str(output_rknn_path))
    if ret != 0:
        raise RuntimeError("Failed to export RKNN model")

    rknn.release()
    print(f"[rknn] SUCCESS: Exported {output_rknn_path}")


def main():
    parser = argparse.ArgumentParser(description="Convert Rawhead ONNX to RV1126B RKNN INT8 model")
    parser.add_argument("--onnx", required=True, type=Path, help="Input rawhead .onnx path")
    parser.add_argument("--out", required=True, type=Path, help="Target .rknn output path")
    parser.add_argument("--dataset", required=True, type=Path, help="Calibration dataset .txt listing image paths")
    args = parser.parse_args()

    convert_onnx_to_rknn(args.onnx, args.out, args.dataset)


if __name__ == "__main__":
    main()
