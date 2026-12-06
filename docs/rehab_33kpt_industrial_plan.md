# 方案审查文档：工业级高精度 33 点姿态检测微调、对比评测与端侧部署方案

## 1. 目标与约束
- **场景定位**：reCamera（SG2002 单核 RISC-V 1GHz, 256MB DDR3）与 reCamera Pro（RV1126B 双核 A7 1GHz, 3 TOPS NPU）物理康复/动作分析应用。
- **拓扑标准**：BlazePose 33 点全拓扑（保留足跟、足指、手腕指节、胸骨中轴）。
- **质量目标**：
  1. 解决小样本快速微调带来的置信度偏低（~0.5）与末梢关键点泛化不足问题，达到工业级精度与稳定性。
  2. 建立标准化独立的 Train/Test 数据集划分。
  3. 执行严格的对照实验：量化评估新模型在重合 17 点上较原始预训练模型的衰退率，以及扩展 16 点的绝对可用度。
  4. 产物必须直接编译为 INT8 格式（RV1126B 为 `.rknn`，SG2002 为 `.cvimodel`）。

---

## 2. 数据工程架构
1. **真实场景数据源**：
   - 采用 MS COCO val2017（5,000 张高分辨率真实世界场景图片，含日常活动、运动、复杂遮挡、多样视角）。
2. **高精度伪标签蒸馏 (Teacher Model)**：
   - 采用 Google 官方高精度模型 `pose_landmarker_heavy.task`（而非轻量版），作为强监督教师模型。
3. **质量过滤门禁 (Quality Gate)**：
   - 人体目标最小尺寸阈值：像素边界框宽度与高度均 $\ge 100 \times 100$，滤除远景小目标噪点。
   - 姿态检出置信度阈值：检测置信度 $\ge 0.65$。
   - 关键点有效率阈值：可见关键点数量 $\ge 25$（排除极端截断/仅露出头部的样本）。
4. **切分规范**：
   - 严格划分为 80% Train（训练集）与 20% Test（独立测试集），测试集在训练过程中全程隔离。
   - 包含水平翻转增强索引映射 `flip_idx`（33 点镜像对应关系）。

---

## 3. 模型训练与微调策略
1. **基干权重**：`yolo11n-pose.pt`。
2. **结构调整**：
   - 将 `Detect` 模块中的关键点卷积头 `cv4` 输出通道由 51 ($17 \times 3$) 扩展为 99 ($33 \times 3$)。
   - 保持 3 尺度输出结构：Stride 8 ($80\times 80$)、Stride 16 ($40\times 40$)、Stride 32 ($20\times 20$)。
3. **训练参数**：
   - 训练平台：Google Colab Tesla T4 GPU。
   - 参数配置：`epochs=100`, `batch=32`, `imgsz=640`。
   - 损失函数权重：Box 7.5, Pose 12.0, Kobj 1.0, Cls 0.5, Dfl 1.5。

---

## 4. 定量评测体系与衰退分析协议 (Benchmark Protocol)
在完全隔离的 20% 测试集上运行自动化对比脚本 `benchmark_precision.py`：
1. **对比基准**：
   - Baseline：官方 `yolo11n-pose.pt` (COCO 17 点标准)
   - Target：新训练的 `yolo11n_pose_33kpt` (BlazePose 33 点标准)
   - 评价基准 (Ground Truth)：MediaPipe Pose Heavy 教师标注
2. **评测指标**：
   - **检测能力**：边界框 $mAP_{50}(B)$、Recall。
   - **重合 17 点保真度与衰退率**：
     - 共有 17 点平均像素 L2 距离误差。
     - $PCK@0.05$（预测点落在人体边界框对角线 5% 范围内的比例，精细精度）。
     - $PCK@0.10$（粗略精度）。
     - 相对退化百分比：$\frac{Error_{target} - Error_{baseline}}{Error_{baseline}} \times 100\%$。
   - **新增 16 点（康复关键点：足跟、足指、手指节、胸骨）绝对指标**：
     - $PCK@0.05$ 与 $PCK@0.10$。
     - 平均置信度分布与检出稳定性。

---

## 5. 端侧推理、剪枝与量化部署
1. **Rawhead 剪枝**：
   - 从 PyTorch 模型导出仅保留 9 个叶子分支卷积输出的 ONNX 模型（去除 DFL/Softmax 计算图），对齐 fall-detection 生产基线。
2. **RV1126B INT8 RKNN 转换**：
   - 工具：`rknn-toolkit2 2.3.2`。
   - 平台与参数：`target_platform='rv1126b'`, `asymmetric_quantized-8`。
   - 预处理烘焙：`mean=0, std=255`，使设备端由 RGA 硬件 letterbox 直接输出 RAW uint8 喂入 NPU。
3. **SG2002 INT8 cvimodel 转换**：
   - 工具：`tpu-mlir 1.30.2`。
   - 流程：`model_transform.py` (scale=1/255) $\to$ `run_calibration.py` (KL 散度量化表) $\to$ `model_deploy.py --chip cv181x --quantize INT8`。
4. **运行时业务防护**：
   - 缺失关键点安全防御：任意关键点缺失或置信度低于阈值（0.4）时返回 `None`/`UNKNOWN`，防止产生伪代偿角度。
   - 3 帧防抖状态机：代偿必须连续 3 帧以上触发才进入真实告警状态。

---

## 6. 请审查要点
1. 数据集构建与过滤策略是否存在潜在偏差（如运动视角、截断人体样本对微调的影响）？
2. 评测协议中的指标设计是否足够客观量化模型衰退与增益？
3. 端侧量化（尤其是 33 点长向量在 INT8 下量化精度损失控制）是否有遗漏风险或补充建议？
