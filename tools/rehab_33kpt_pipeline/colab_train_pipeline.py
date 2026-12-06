#!/usr/bin/env python3
"""
colab_train_pipeline.py -- Top-level Python runner for Colab GPU execution.
Designed to be invoked via:
    colab-fleet train rehab-train tools/rehab_33kpt_pipeline/colab_train_pipeline.py -- --epochs 50 --batch 32 --imgsz 640
"""
import argparse
import os
import subprocess
import sys
from pathlib import Path


def run_cmd(cmd, cwd=None):
    print(f"\n[cmd] {' '.join(str(x) for x in cmd)} (cwd={cwd})", flush=True)
    res = subprocess.run(cmd, cwd=cwd)
    if res.returncode != 0:
        raise RuntimeError(f"Command failed with exit code {res.returncode}")


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--epochs", type=int, default=50)
    parser.add_argument("--batch", type=int, default=32)
    parser.add_argument("--imgsz", type=int, default=640)
    args = parser.parse_args()

    print("==========================================================", flush=True)
    print("Step 1: Installing dependencies in Colab kernel container", flush=True)
    print("==========================================================", flush=True)
    run_cmd([sys.executable, "-m", "pip", "install", "--upgrade", "pip"])
    run_cmd([sys.executable, "-m", "pip", "install", "ultralytics", "mediapipe", "opencv-python-headless", "onnx", "onnxruntime", "pyyaml"])

    work_dir = Path("/content/rehab_33kpt_work")
    artifacts_dir = Path("/content/rehab_artifacts")
    pipeline_dir = Path("/content/rehab_pipeline")

    work_dir.mkdir(parents=True, exist_ok=True)
    artifacts_dir.mkdir(parents=True, exist_ok=True)
    raw_data_dir = work_dir / "raw_data"
    dataset_dir = work_dir / "dataset"
    raw_data_dir.mkdir(parents=True, exist_ok=True)
    dataset_dir.mkdir(parents=True, exist_ok=True)

    print("==========================================================", flush=True)
    print("Step 2: Preparing dataset images", flush=True)
    print("==========================================================", flush=True)
    flag_file = raw_data_dir / ".download_done"
    if not flag_file.exists():
        import urllib.request
        import zipfile
        url = "https://github.com/ultralytics/assets/releases/download/v0.0.0/coco8-pose.zip"
        zip_path = raw_data_dir / "coco8-pose.zip"
        print(f"[download] Fetching athletic reference samples from {url}...", flush=True)
        urllib.request.urlretrieve(url, zip_path)
        with zipfile.ZipFile(zip_path, "r") as zf:
            bad = zf.testzip()
            if bad is not None:
                raise RuntimeError(f"Corrupt entry in {zip_path}: {bad}")
            zf.extractall(raw_data_dir)
        flag_file.write_text("done")

    print("==========================================================", flush=True)
    print("Step 3: BlazePose 33-Keypoint Distillation", flush=True)
    print("==========================================================", flush=True)
    distill_script = pipeline_dir / "generate_dataset_33kpt.py"
    run_cmd([
        sys.executable, str(distill_script),
        "--input-dir", str(raw_data_dir),
        "--output-dir", str(dataset_dir),
        "--min-conf", "0.5"
    ])

    print("==========================================================", flush=True)
    print("Step 4: Fine-tuning YOLO11n-Pose on 33 Keypoints", flush=True)
    print("==========================================================", flush=True)
    train_script = pipeline_dir / "train_yolo11n_pose_33kpt.py"
    # Ensure current directory is pipeline_dir so imports resolve
    sys.path.insert(0, str(pipeline_dir))
    run_cmd([
        sys.executable, str(train_script),
        "--data", str(dataset_dir / "rehab_33kpt.yaml"),
        "--epochs", str(args.epochs),
        "--batch", str(args.batch),
        "--imgsz", str(args.imgsz),
        "--device", "0",
        "--out-dir", str(artifacts_dir)
    ], cwd=str(pipeline_dir))

    print("==========================================================", flush=True)
    print("Step 5: Packaging Artifacts", flush=True)
    print("==========================================================", flush=True)
    archive_tar = work_dir / "rehab_33kpt_artifacts.tar.gz"
    run_cmd(["tar", "-czf", str(archive_tar), "."], cwd=str(artifacts_dir))
    print(f"[success] Artifacts created: {archive_tar}", flush=True)
    print("==========================================================", flush=True)
    print("Training and rawhead export finished successfully!", flush=True)
    print("==========================================================", flush=True)


if __name__ == "__main__":
    main()
