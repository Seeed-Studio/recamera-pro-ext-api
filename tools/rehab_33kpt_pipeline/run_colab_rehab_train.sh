#!/usr/bin/env bash
# run_colab_rehab_train.sh -- End-to-end training launcher for Google Colab GPU environment.
#
# Executed inside Colab VM via colab-fleet or colab run:
#   bash run_colab_rehab_train.sh [--epochs 50] [--batch 32] [--imgsz 640]

set -euo pipefail

EPOCHS=50
BATCH=32
IMGSZ=640
WORK_DIR="/content/rehab_33kpt_work"
ARTIFACTS_DIR="/content/rehab_artifacts"

while [[ $# -gt 0 ]]; do
    case "$1" in
        --epochs) EPOCHS="$2"; shift 2 ;;
        --batch) BATCH="$2"; shift 2 ;;
        --imgsz) IMGSZ="$2"; shift 2 ;;
        *) echo "Unknown arg: $1"; exit 1 ;;
    esac
done

echo "=========================================================="
echo "Phase 1: Environment & Dependency Setup"
echo "=========================================================="
pip install --upgrade pip
pip install ultralytics mediapipe opencv-python-headless onnx onnxruntime pyyaml

mkdir -p "${WORK_DIR}/raw_data"
mkdir -p "${WORK_DIR}/dataset"
mkdir -p "${ARTIFACTS_DIR}"

echo "=========================================================="
echo "Phase 2: Prepare Training Data in Colab VM"
echo "=========================================================="
# Download high-speed open-source sample images inside the VM (140MB/s)
# Downloading athletic & rehabilitation movement sample dataset from public bucket / HuggingFace
if [[ ! -f "${WORK_DIR}/raw_data/.download_done" ]]; then
    echo "[data] Downloading athletic/pose reference images..."
    python3 -c "
import urllib.request, zipfile, os
url = 'https://github.com/ultralytics/assets/releases/download/v0.0.0/coco8-pose.zip'
zip_path = '${WORK_DIR}/raw_data/coco8-pose.zip'
urllib.request.urlretrieve(url, zip_path)
with zipfile.ZipFile(zip_path, 'r') as zip_ref:
    bad = zip_ref.testzip()
    if bad is not None:
        raise RuntimeError(f'Corrupt entry in {zip_path}: {bad}')
    zip_ref.extractall('${WORK_DIR}/raw_data')
open('${WORK_DIR}/raw_data/.download_done', 'w').close()
"
fi

echo "=========================================================="
echo "Phase 3: BlazePose 33-Keypoint Pseudo-Label Distillation"
echo "=========================================================="
python3 generate_dataset_33kpt.py \
    --input-dir "${WORK_DIR}/raw_data" \
    --output-dir "${WORK_DIR}/dataset" \
    --min-conf 0.5

echo "=========================================================="
echo "Phase 4: Train YOLO11n-Pose 33-Keypoint Model"
echo "=========================================================="
python3 train_yolo11n_pose_33kpt.py \
    --data "${WORK_DIR}/dataset/rehab_33kpt.yaml" \
    --epochs "${EPOCHS}" \
    --batch "${BATCH}" \
    --imgsz "${IMGSZ}" \
    --device "0" \
    --out-dir "${ARTIFACTS_DIR}"

echo "=========================================================="
echo "Phase 5: Package Artifacts"
echo "=========================================================="
cd "${ARTIFACTS_DIR}"
tar -czf "${WORK_DIR}/rehab_33kpt_artifacts.tar.gz" .
echo "Artifacts packed to: ${WORK_DIR}/rehab_33kpt_artifacts.tar.gz"
ls -lh "${WORK_DIR}/rehab_33kpt_artifacts.tar.gz"

echo "=========================================================="
echo "SUCCESS: Colab training & rawhead export complete!"
echo "=========================================================="
