#!/usr/bin/env python3
"""
train_yolo11n_pose_33kpt.py -- Fine-tune YOLO11n-pose on 33-keypoint dataset and export rawhead ONNX.
"""
import argparse
import sys
from pathlib import Path
from ultralytics import YOLO


def train_and_export(data_yaml: Path, epochs: int, imgsz: int, batch: int, device: str, out_dir: Path):
    out_dir.mkdir(parents=True, exist_ok=True)

    print(f"[train] Initializing YOLO11n-pose from pretrained weights...")
    model = YOLO("yolo11n-pose.pt")

    print(f"[train] Starting training for {epochs} epochs (imgsz={imgsz}, batch={batch}, device={device})...")
    results = model.train(
        data=str(data_yaml.resolve()),
        epochs=epochs,
        imgsz=imgsz,
        batch=batch,
        device=device,
        project=str(out_dir / "runs"),
        name="rehab_33kpt",
        save=True,
        plots=True,
        workers=4,
        close_mosaic=10,
    )

    best_pt = Path(results.save_dir) / "weights" / "best.pt"
    if not best_pt.exists():
        best_pt = Path(results.save_dir) / "weights" / "last.pt"

    print(f"[train] Training finished! Best checkpoint: {best_pt}")

    # Copy checkpoint
    target_pt = out_dir / "yolo11n_pose_33kpt_best.pt"
    import shutil
    shutil.copy2(best_pt, target_pt)
    print(f"[train] Copied checkpoint to {target_pt}")

    # Export rawhead ONNX
    rawhead_onnx = out_dir / f"yolo11n_pose_33kpt_rawhead_{imgsz}.onnx"
    from export_rawhead_33kpt import export_rawhead
    export_rawhead(target_pt, rawhead_onnx, imgsz=imgsz, kpt_count=33)

    print(f"[train] Pipeline complete! Output: {rawhead_onnx}")
    return rawhead_onnx


def main():
    parser = argparse.ArgumentParser(description="Train YOLO11n-Pose 33-kpt and export Rawhead ONNX")
    parser.add_argument("--data", required=True, type=Path, help="Path to rehab_33kpt.yaml")
    parser.add_argument("--epochs", type=int, default=50, help="Number of training epochs")
    parser.add_argument("--imgsz", type=int, default=640, help="Image size (640 for RV1126B, 320 for SG2002)")
    parser.add_argument("--batch", type=int, default=32, help="Batch size")
    parser.add_argument("--device", default="0", help="CUDA device index or 'cpu'")
    parser.add_argument("--out-dir", default=Path("./artifacts"), type=Path, help="Output directory")
    args = parser.parse_args()

    train_and_export(args.data, args.epochs, args.imgsz, args.batch, args.device, args.out_dir)


if __name__ == "__main__":
    main()
