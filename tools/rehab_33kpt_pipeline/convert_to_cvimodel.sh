#!/usr/bin/env bash
# convert_to_cvimodel.sh -- Compile rawhead ONNX into INT8 cvimodel for SG2002 (Cvitek cv181x).
#
# Requires: tpu-mlir Docker container or environment initialized.
# Usage:
#   ./convert_to_cvimodel.sh --onnx yolo11n_pose_33kpt_rawhead_640.onnx --cali cali_dataset/ --out-dir ./build_cvimodel

set -euo pipefail

ONNX_FILE=""
CALI_DIR=""
OUT_DIR="./build_cvimodel"
CHIP="cv181x"
IMGSZ=640

while [[ $# -gt 0 ]]; do
    case "$1" in
        --onnx) ONNX_FILE="$2"; shift 2 ;;
        --cali) CALI_DIR="$2"; shift 2 ;;
        --out-dir) OUT_DIR="$2"; shift 2 ;;
        --imgsz) IMGSZ="$2"; shift 2 ;;
        --chip) CHIP="$2"; shift 2 ;;
        *) echo "Unknown arg: $1"; exit 1 ;;
    esac
done

if [[ -z "$ONNX_FILE" || -z "$CALI_DIR" ]]; then
    echo "Usage: $0 --onnx <model.onnx> --cali <cali_img_dir> [--out-dir <out>] [--imgsz 640]"
    exit 1
fi

mkdir -p "$OUT_DIR"
MODEL_NAME="yolo11n_pose_33kpt_${IMGSZ}"

echo "=========================================================="
echo "Step 1: Transform ONNX to MLIR"
echo "=========================================================="
model_transform.py \
    --model_name "${MODEL_NAME}" \
    --model_def "${ONNX_FILE}" \
    --input_shapes "[[1,3,${IMGSZ},${IMGSZ}]]" \
    --mean "0.0,0.0,0.0" \
    --scale "0.00392156862745098,0.00392156862745098,0.00392156862745098" \
    --pixel_format "rgb" \
    --keep_aspect_ratio \
    --mlir "${OUT_DIR}/${MODEL_NAME}.mlir"

echo "=========================================================="
echo "Step 2: Generate Calibration Table"
echo "=========================================================="
run_calibration.py \
    "${OUT_DIR}/${MODEL_NAME}.mlir" \
    --dataset "${CALI_DIR}" \
    --input_num 100 \
    -o "${OUT_DIR}/${MODEL_NAME}_cali_table.txt"

echo "=========================================================="
echo "Step 3: Deploy to INT8 cvimodel"
echo "=========================================================="
model_deploy.py \
    --mlir "${OUT_DIR}/${MODEL_NAME}.mlir" \
    --quantize INT8 \
    --chip "${CHIP}" \
    --calibration_table "${OUT_DIR}/${MODEL_NAME}_cali_table.txt" \
    --model "${OUT_DIR}/${MODEL_NAME}_int8.cvimodel"

echo "=========================================================="
echo "SUCCESS: ${OUT_DIR}/${MODEL_NAME}_int8.cvimodel generated"
echo "=========================================================="
