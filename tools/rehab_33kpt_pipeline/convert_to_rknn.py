#!/usr/bin/env python3
"""
convert_to_rknn.py -- Compile rawhead ONNX into INT8/FP16 RKNN model for reCamera Pro (RV1126B).

Strictly mirrors the production configuration in apps/fall-detection & models/convert/convert.py:
- Target platform is 'rv1126b' (librknnrt 2.3.x).
- Normalization: mean=0, std=255 baked into the RKNN model, so device app feeds raw uint8 pixels from RGA.
- Supports calibrating from a dataset dir or explicit dataset.txt list for INT8 quantization.
- FP16 quantization does not require calibration dataset.
"""
import argparse
import sys
from pathlib import Path


def build_dataset_file(dataset_dir: Path, count: int, out_txt: Path) -> Path:
    exts = (".jpg", ".jpeg", ".png", ".bmp")
    imgs = sorted(
        str(p) for p in dataset_dir.iterdir() if p.suffix.lower() in exts
    )
    if not imgs:
        raise SystemExit(f"No calibration images found in {dataset_dir}")
    imgs = imgs[:count]
    out_txt.parent.mkdir(parents=True, exist_ok=True)
    with open(out_txt, "w") as f:
        f.write("\n".join(imgs) + "\n")
    print(f"[dataset] Generated calibration list with {len(imgs)} images -> {out_txt}")
    return out_txt


def convert_onnx_to_rknn(onnx_path: Path, output_rknn_path: Path, dataset_txt: Path | None = None,
                         platform: str = "rv1126b", quant: str = "int8"):
    try:
        from rknn.api import RKNN
    except ImportError:
        print("[error] rknn-toolkit2 is required: pip install rknn-toolkit2", file=sys.stderr)
        sys.exit(1)

    rknn = RKNN(verbose=True)

    print(f"[rknn] Configuring model for {platform} (baked uint8 mean=0, std=255)...")
    rknn.config(
        mean_values=[[0.0, 0.0, 0.0]],
        std_values=[[255.0, 255.0, 255.0]],
        target_platform=platform,
        quantized_dtype="asymmetric_quantized-8",
        optimization_level=3
    )

    print(f"[rknn] Loading ONNX model from {onnx_path}...")
    ret = rknn.load_onnx(model=str(onnx_path))
    if ret != 0:
        raise RuntimeError("Failed to load ONNX model into RKNN")

    do_quant = (quant == "int8")
    dataset_arg = str(dataset_txt) if (do_quant and dataset_txt is not None) else None
    print(f"[rknn] Building RKNN (do_quantization={do_quant}, dataset={dataset_arg})...")
    ret = rknn.build(do_quantization=do_quant, dataset=dataset_arg)
    if ret != 0:
        raise RuntimeError("Failed to build RKNN model")

    output_rknn_path.parent.mkdir(parents=True, exist_ok=True)
    print(f"[rknn] Exporting model to {output_rknn_path}...")
    ret = rknn.export_rknn(str(output_rknn_path))
    if ret != 0:
        raise RuntimeError("Failed to export RKNN model")

    rknn.release()
    print(f"[rknn] SUCCESS: Exported {output_rknn_path}")


def main():
    parser = argparse.ArgumentParser(description="Convert Rawhead ONNX to RV1126B RKNN model (Fall-detection aligned)")
    parser.add_argument("--onnx", required=True, type=Path, help="Input rawhead .onnx path")
    parser.add_argument("--out", required=True, type=Path, help="Target .rknn output path")
    parser.add_argument("--dataset", type=Path, help="Calibration dataset .txt listing image paths (required for INT8)")
    parser.add_argument("--dataset-dir", type=Path, help="Directory of calibration images (generates dataset.txt)")
    parser.add_argument("--dataset-count", type=int, default=100, help="Number of calibration images (default 100)")
    parser.add_argument("--platform", default="rv1126b", help="Target platform string (default: rv1126b)")
    parser.add_argument("--quant", choices=["int8", "fp16"], default="int8", help="Quantization mode (default: int8)")
    args = parser.parse_args()

    cali_txt = args.dataset
    if args.quant == "int8":
        if cali_txt is None:
            if args.dataset_dir is None:
                # Fallback to existing project calibration list if available
                fallback = Path("/workspace/recamera_pro/models/rawhead/yolo11n_pose_rawhead_int8.dataset.txt")
                if fallback.exists():
                    cali_txt = fallback
                else:
                    raise SystemExit("Either --dataset <file.txt> or --dataset-dir <dir> is required for INT8 quantization")
            else:
                cali_txt = Path(args.out).with_suffix(".dataset.txt")
                build_dataset_file(args.dataset_dir, args.dataset_count, cali_txt)
    else:
        cali_txt = None

    convert_onnx_to_rknn(args.onnx, args.out, cali_txt, platform=args.platform, quant=args.quant)


if __name__ == "__main__":
    main()

