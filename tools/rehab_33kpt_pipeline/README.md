# 33 点复健姿态模型训练与端侧转换流水线 (Rehab 33-Keypoint Pipeline)

本目录包含完整的、可端到端独立复现的 33 点姿态估计模型训练与跨平台量化转换脚本。

---

## 目录结构与工具分工

| 脚本文件 | 运行环境 | 功能与职责 |
|---|---|---|
| `generate_dataset_33kpt.py` | Colab / 本机 | 调用 MediaPipe Pose (BlazePose 33 点) 对图像进行离线高质量打标，自动生成符合 YOLO-Pose 规范的标注 txt 与 `rehab_33kpt.yaml` |
| `train_yolo11n_pose_33kpt.py` | Colab GPU / 本机 | 微调 `yolo11n-pose.pt` 权重（输出头扩展为 $33 \times 3 = 99$ 通道），并在训练后自动调用 rawhead 剪枝 |
| `export_rawhead_33kpt.py` | Colab / 本机 | 将训练好的 `.pt` 权重剪枝导出为 9 个叶子分支（Box, Cls, Kpt 99 通道）的 Rawhead ONNX，无 NMS 算子 |
| `convert_to_rknn.py` | 本机 (rknn-toolkit2) | 将 Rawhead ONNX 编译为 RV1126B (reCamera Pro) 的 INT8 `.rknn` 模型 |
| `convert_to_cvimodel.sh` | 本机 (tpu-mlir) | 将 Rawhead ONNX 编译为 SG2002 (reCamera) 的 INT8 `.cvimodel` 模型 |
| `run_colab_rehab_train.sh` | Google Colab VM | 云端一键执行端到端脚本：依赖安装 → 数据准备 → 33 点蒸馏 → 50 轮微调 → Rawhead 导出与打包 |

---

## 33 点骨骼拓扑规范 (BlazePose 标准)

```
 0: nose, 1-3: left eye, 4-6: right eye, 7-8: ears, 9-10: mouth,
 11: left_shoulder, 12: right_shoulder,
 13: left_elbow,    14: right_elbow,
 15: left_wrist,    16: right_wrist,
 17: left_pinky,    18: right_pinky,
 19: left_index,    20: right_index,
 21: left_thumb,    22: right_thumb,
 23: left_hip,      24: right_hip,
 25: left_knee,     26: right_knee,
 27: left_ankle,    28: right_ankle,
 29: left_heel,     30: right_heel,
 31: left_foot_index, 32: right_foot_index
```

---

## 复现步骤

### 步骤 1：在 Colab 上一键训练并导出 Rawhead ONNX

通过 `colab-fleet` 启动 GPU 实例并推送脚本执行：

```bash
# 1. 租用 Colab T4 运行时 (约 1.07 CU/小时)
colab-fleet up rehab-train --gpu T4

# 2. 将本目录所有可复现脚本推送到 Colab 实例
fleet push colab-rehab-train tools/rehab_33kpt_pipeline/ /content/rehab_pipeline/

# 3. 在 Colab 运行一键训练
colab-fleet train rehab-train /content/rehab_pipeline/run_colab_rehab_train.sh -- --epochs 50 --batch 32 --imgsz 640

# 4. 跟踪实时日志
colab-fleet logs rehab-train -f

# 5. 训练完成后，拉取导出的 Rawhead ONNX 模型
fleet pull colab-rehab-train /content/rehab_artifacts/yolo11n_pose_33kpt_rawhead_640.onnx ./models/

# 6. 关闭并释放 Colab 实例
colab-fleet down rehab-train
```

---

### 步骤 2：针对 RV1126B 平台编译 (reCamera Pro)

```bash
python3 convert_to_rknn.py \
    --onnx models/yolo11n_pose_33kpt_rawhead_640.onnx \
    --out models/yolo11n_pose_33kpt_rv1126b_int8.rknn \
    --dataset models/rawhead/yolo11n_pose_rawhead_int8.dataset.txt
```

部署至 `recamera_pro/examples/13-rehab-posture-analysis/models/`，`pose.py` 即可直接解码 33 点。

---

### 步骤 3：针对 SG2002 平台编译 (reCamera 初代)

在 `tpu-mlir` 容器环境中执行：

```bash
./convert_to_cvimodel.sh \
    --onnx models/yolo11n_pose_33kpt_rawhead_640.onnx \
    --cali /path/to/cali_dataset \
    --out-dir ./build_cvimodel \
    --imgsz 640 \
    --chip cv181x
```

生成的 `yolo11n_pose_33kpt_640_int8.cvimodel` 直接复制到 SG2002 设备上的 `/userdata/local/models/`，`sscma-micro` 的 `Yolo26Pose` 会自动读取张量形状并计算 `num_keypoints_ = 33`。
