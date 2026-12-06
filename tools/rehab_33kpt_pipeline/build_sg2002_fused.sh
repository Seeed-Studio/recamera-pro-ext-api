#!/usr/bin/env bash
# build_sg2002_fused.sh -- Compile Fused Head 33-kpt Pose ONNX to SG2002 cvimodel.
#
# Hardware Target: Sophgo SG2002 (Cvitek cv181x TPU, 1.0 TOPS)
# Features:
#   1. Fused Head single output [1, 104, 8400] in FLOAT32 (no INT8 postprocess bug).
#   2. Hardware baked UINT8 'images_raw' input via --fuse_preprocess & --quant_input.
#   3. Int8 activation quantization using 100 calibration frames.

set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
WORK_DIR="$(cd "${SCRIPT_DIR}/../../examples/13-rehab-posture-analysis/models" && pwd)"
CALIB_SOURCE="$(cd "${SCRIPT_DIR}/../../../model_conversion/recamera_yolo_detection/COCO2017" && pwd)"

FUSED_ONNX="${WORK_DIR}/yolo11n_pose_33kpt_fused_640.onnx"
OUTPUT_MODEL="${WORK_DIR}/yolo11n_pose_33kpt_fused_sg2002_int8.cvimodel"
BUILD_TEMP="${WORK_DIR}/build_cvimodel_fused"

mkdir -p "${BUILD_TEMP}/calib"
cp -f "${FUSED_ONNX}" "${BUILD_TEMP}/yolo11n_pose_33kpt_fused_640.onnx"

# Copy 100 calibration images
echo "[build] Preparing 100 calibration images..."
mapfile -t CALIB_FILES < <(find "${CALIB_SOURCE}" -maxdepth 1 -type f -name "*.jpg" | head -n 100)
for f in "${CALIB_FILES[@]}"; do
    cp "$f" "${BUILD_TEMP}/calib/"
done

echo "=========================================================="
echo "Step 1: Transforming ONNX to MLIR inside Docker"
echo "=========================================================="
docker run --rm \
    -v "${BUILD_TEMP}:/workspace" \
    recamera-tpu-mlir:1.7 \
    model_transform \
    --model_name yolo11n_pose_33kpt_fused \
    --model_def /workspace/yolo11n_pose_33kpt_fused_640.onnx \
    --input_shapes "[[1,3,640,640]]" \
    --mean "0.0,0.0,0.0" \
    --scale "0.00392156862745098,0.00392156862745098,0.00392156862745098" \
    --pixel_format rgb \
    --keep_aspect_ratio \
    --output_names output0 \
    --mlir /workspace/yolo11n_pose_33kpt_fused.mlir

echo "=========================================================="
echo "Step 2: Generating Calibration Table"
echo "=========================================================="
docker run --rm \
    -v "${BUILD_TEMP}:/workspace" \
    recamera-tpu-mlir:1.7 \
    run_calibration.py \
    /workspace/yolo11n_pose_33kpt_fused.mlir \
    --dataset /workspace/calib \
    --input_num 100 \
    -o /workspace/yolo11n_pose_33kpt_fused_cali.table

echo "=========================================================="
echo "Step 3: Deploying INT8 cvimodel for cv181x (FP32 output)"
echo "=========================================================="
docker run --rm \
    -v "${BUILD_TEMP}:/workspace" \
    recamera-tpu-mlir:1.7 \
    model_deploy \
    --mlir /workspace/yolo11n_pose_33kpt_fused.mlir \
    --chip cv181x \
    --quantize INT8 \
    --calibration_table /workspace/yolo11n_pose_33kpt_fused_cali.table \
    --quant_input \
    --customization_format RGB_PACKED \
    --fuse_preprocess \
    --aligned_input \
    --model /workspace/yolo11n_pose_33kpt_fused_sg2002_int8.cvimodel

cp -f "${BUILD_TEMP}/yolo11n_pose_33kpt_fused_sg2002_int8.cvimodel" "${OUTPUT_MODEL}"

echo "=========================================================="
echo "SUCCESS: ${OUTPUT_MODEL} successfully built!"
echo "=========================================================="
ls -lh "${OUTPUT_MODEL}"
