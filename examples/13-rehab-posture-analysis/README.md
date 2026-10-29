# 13 · 复健姿态分析（rehab-posture-analysis）

本示例演示面向康复训练（如肩关节活动度训练、深蹲康复）的端侧运动学分析应用：在无 AI 模型与 NPU 负载的情况下，纯数学实时解算人体关节角度（肘/膝关节屈曲、肩关节外展、躯干侧倾、两肩倾斜），基于滑动窗口防抖判定常见代偿动作（耸肩、躯干侧倾），并通过 Result Hub v2 `geometry[]` 在浏览器视频叠加层绘制高亮骨骼连线与量化看板。

## 运动学指标与几何定义

关键点输入严格遵循 **COCO-17** 拓扑规范：
- `0: nose`, `5: l_shoulder`, `6: r_shoulder`, `7: l_elbow`, `8: r_elbow`, `9: l_wrist`, `10: r_wrist`, `11: l_hip`, `12: r_hip`, `13: l_knee`, `14: r_knee`, `15: l_ankle`, `16: r_ankle`

| 指标 | 字段名 | 几何定义 | 正常参考值 |
|---|---|---|---|
| **肘屈曲角** | `elbow_flexion_deg` | 肩-肘-腕三点内夹角（顶点：肘）。伸直为 180°，直角弯曲为 90° | 145°～180° |
| **膝屈曲角** | `knee_flexion_deg` | 髋-膝-踝三点内夹角（顶点：膝）。直立为 180°，深蹲平行约为 90° | 90°～180° |
| **肩外展角** | `shoulder_abduction_deg` | 同侧躯干中轴（肩到髋）与上臂（肩到肘）夹角。手臂自然下垂贴紧躯干为 0°，侧平举为 90°，高举过头为 180° | 0°～180° |
| **躯干侧倾角** | `trunk_lean_deg` | 骨盆中心至两肩中心连线（脊柱中轴）与垂直向下的夹角绝对值。垂直站立为 0° | 0°～10° |
| **两肩倾斜角** | `shoulder_tilt_deg` | 左肩到右肩向量与水平线的夹角绝对值。平肩为 0° | 0°～8° |

## 代偿判据与状态机

在康复训练（例如肩部外展受限患者尝试举高手臂）中，患者容易出现利用颈部肌肉耸肩或弯曲躯干侧倾的"代偿"行为。

1. **耸肩代偿 (Shoulder Shrug)**：
   - 判据：`shoulder_tilt_deg > shrug_threshold_deg`（默认阈值：10.0°）
   - 防抖机制：连续 3 帧满足阈值触发 `shoulder_shrug = True`；连续 3 帧低于阈值恢复 `False`。
2. **躯干侧倾代偿 (Trunk Lean)**：
   - 判据：`trunk_lean_deg > trunk_lean_threshold_deg`（默认阈值：12.0°）
   - 防抖机制：连续 3 帧满足阈值触发 `trunk_lean = True`；连续 3 帧低于阈值恢复 `False`。
3. **无效/缺失点保护 (Missing Keypoint Protection)**：
   - 关键点置信度低于 `min_conf`（默认 0.4）或坐标包含非有限数（NaN/Inf）时，对应关节角严格输出为 `None`（禁止填充 0 或 NaN）。
   - 判定依赖的关键点缺失时，代偿输出状态为 `None`（未知），不误判为无代偿（`False`）。

## 图元呈现（Result Hub v2 geometry[]）

应用构建纯规范 Result Hub v2 图元，在浏览器端完成无感知无延迟渲染：
- **骨骼拓扑**：
  - 正常肢体：青色 (`#00c8ff`) 或黄色 (`#ffd400`)，线宽 3.0。
  - 代偿肢体：检测到耸肩时，两肩连线高亮为鲜艳红 (`#ff3333`) 并加粗至线宽 6.0；检测到躯干侧倾时，躯干侧连线及代偿侧手臂高亮为红色粗线。
- **右上角半透明看板 (HUD)**：
  - 半透明深色背景框 (`#10203080`, opacity 0.7)。
  - 动态显示：当前训练项目、左右肩外展角、左右肘膝关节角度。
  - 总体代偿状态：正常显示绿色 `Status: NORMAL` (`#00ff66`)，检出代偿时显示红色警示 `Status: COMPENSATION DETECTED` (`#ff3333`)。

## 文件结构

| 文件 | 说明 |
|---|---|
| `kinematics.py` | 纯数学几何与运动学分析纯函数、`DebounceFilter` 状态机、`RehabKinematicsAnalyzer`，无硬件依赖 |
| `renderer.py` | `RehabGeometryRenderer`：使用 `kit.geometry.GeometryBuilder` 组装骨骼高亮线段与看板图元 |
| `app.py` | 继承 `kit.app.App`，支持 live 相机循环与离线仿真模式（单步 `step()` 与 `--frames` 测试） |
| `manifest.json` | 规范 manifest v2；声明 `camera.frames`、`result.publish`、`render.geometry` 与动态配置参数 |
| `test_rehab_analysis.py` | 单元测试：几何夹具已知角度校验、缺失点保护、防抖触发与恢复、离线运行仿真 |
| `README.md` | 本文档 |

## 运行与测试

### 1. 运行单元测试

```bash
cd /home/harvest/project/recamera/recamera_pro
.venv/bin/pytest examples/13-rehab-posture-analysis/ -v
```

### 2. 本地/CI 离线仿真运行

支持指定帧数运行模拟动作并在结束后正常退出，不阻塞自动化流水线：

```bash
cd /home/harvest/project/recamera/recamera_pro
.venv/bin/python3 examples/13-rehab-posture-analysis/app.py --frames 60
```

输出示例：
```
[rehab-sim] Frame 018/060 | L_Abd:  79.4° | Shrug: NORMAL   | Trunk: NORMAL   | Status: NORMAL
[rehab-sim] Frame 019/060 | L_Abd:  82.1° | Shrug: NORMAL   | Trunk: NORMAL   | Status: NORMAL
[rehab-sim] Frame 020/060 | L_Abd:  84.6° | Shrug: DETECTED | Trunk: NORMAL   | Status: COMPENSATION DETECTED
...
[rehab-sim] Frame 035/060 | L_Abd:  95.1° | Shrug: DETECTED | Trunk: NORMAL   | Status: COMPENSATION DETECTED
[rehab-sim] Frame 036/060 | L_Abd:  93.7° | Shrug: NORMAL   | Trunk: NORMAL   | Status: NORMAL
```

### 3. 设备端部署运行

按标准应用打包安装流程发布到 reCamera Pro 设备：

```bash
curl -s -X POST http://127.0.0.1:8130/api/appMgr/start \
     -H 'Content-Type: application/json' \
     -d '{"id":"rehab-posture-analysis"}'
```

在浏览器打开 `https://<设备IP>/preview`，在叠加层即可看到实时骨骼连线与右上角康复运动看板。
