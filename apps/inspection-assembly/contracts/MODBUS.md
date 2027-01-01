# Modbus TCP 契约 v2（Demo B：装配缺件 + 尺寸）

服务端：pymodbus，TCP，**unit id = 1**。
每次判定的写入顺序固定：**先原子更新保持寄存器，再写线圈**。
消费方读到线圈翻转时，寄存器内容已经是同一次判定的数据。

应用包固定使用 **pymodbus 3.15.0**。服务端使用 `SimDevice` / `SimData`
初始化四个独立地址空间，运行期通过 server 的 `async_getValues` /
`async_setValues` 在同一事件循环内读写。不要恢复 `ModbusSlaveContext`、
`zero_mode` 或旧 datastore 的同步 `getValues` / `setValues`：随包版本已移除
这些接口。协议地址仍从 0 开始，PLC 寄存器配置无需迁移。

在仓库根目录执行 `uv run pytest apps/inspection-assembly/tests/test_modbus_server.py`
可用随包版本验证真实 TCP 读写、心跳、启停及受控检测帧；该测试不验证相机/NPU。

## 寄存器表

| 类型/地址 | 含义 |
|---|---|
| Coil 0 | NG（与 Coil 1 互斥） |
| Coil 1 | OK（与 Coil 0 互斥） |
| HR 0 | 主缺陷类别 ID（本帧最高分框的类别；无缺陷时 0） |
| HR 1 | 缺陷数 |
| HR 2 | bbox cx，归一化 ×10000 |
| HR 3 | bbox cy，归一化 ×10000 |
| HR 4 | bbox w，归一化 ×10000 |
| HR 5 | bbox h，归一化 ×10000 |
| HR 6 | 心跳 Unix 秒，uint32 高字 |
| HR 7 | 心跳 Unix 秒，uint32 低字 |
| HR 8 | 缺件数（`assembly.missing` 的长度） |
| HR 9 | 多余件数（`assembly.extra` 的长度） |
| HR 10 | 主尺寸测量值（毫米 ×100，长边） |
| HR 11 | 公差判定码：0 ok / 1 undersize / 2 oversize / 3 not_found / 4 uncalibrated |
| HR 12 | 判定有效标志：1 = 判定有效，0 = 没有有效结果（0.1.6 新增，旧版本恒为 0） |

HR 0–7 与 Demo A（v1）逐位相同，v2 只在尾部追加 HR 8–11。只读 HR 0–7 的
既有 PLC 程序不受影响。

## 编码规则

- HR 全部为 16 位无符号，范围 [0, 65535]。
- 归一化坐标编码：`round(v * 10000)`，先把 v 夹到 [0,1]，因此 HR 2–5 ∈ [0,10000]。
- HR 2–5 取主缺陷框（最高分框）。无缺陷（OK）时 HR 0–5 全部写 0。
- 心跳：`ts = int(time.time())`，`HR6 = (ts >> 16) & 0xFFFF`，`HR7 = ts & 0xFFFF`。
  心跳按 `modbus.heartbeat_interval_s` 独立刷新，不依赖是否有新判定。
- Coil：NG 时 `(Coil0, Coil1) = (1, 0)`；OK 时 `(0, 1)`。二者永远不同时为 1。
- 两个线圈都为 0 表示**没有有效结果**，**不能当合格**，见下文「没有新判定」。
  只在 Coil 1 为 1 时放行，不要用「Coil 0 为 0」推断合格；读取失败也按没有结果处理。
  v2 的 NG 可以由**缺陷、缺件、多余件、尺寸超差**中的任一条触发
  （`rules.ng_on_*` 可逐条关闭），线圈本身不区分原因；原因在 MQTT 的
  `verdict_reasons` 里，Modbus 侧靠 HR 1 / 8 / 9 / 11 分辨。
- HR 8/9 越界同样饱和到 65535。
- HR 10 的毫米值 `round(mm * 100)`，负值写 0，上限 655.35 mm。取的是
  `DimensionResult.primary`——**有不合格项时取第一个不合格项，否则取第一条测量**，
  与 HR 11 永远来自同一条测量。
- 没配尺寸模块、或标定失败时：HR 10 = 0，HR 11 = 4（uncalibrated）。
  测量项找不到目标轮廓时：HR 10 = 0，HR 11 = 3（not_found）。
  **HR 10 = 0 不代表"量到 0 mm"**，必须先读 HR 11 才能解释 HR 10。

## 没有新判定 ⇒ 两个线圈都为 0

判定所用的画面超过 `modbus.stale_frame_s`（默认 5 秒）还没有更新的判定时，两个线圈和 HR 12 都写 0。
画面中断或卡住、推理卡住都会触发；检查间隔不超过 0.25 秒。应用停止或因错误退出时，
先清零再关闭端口。

- **心跳 HR 6/7 照常递增**，只说明应用还在运行，不说明判定有效。判断结果能不能用，看线圈或 HR 12。
- HR 0–5、8–11 保留最后一次判定，供追溯。只读寄存器的程序必须同时检查 HR 12。
- 画面恢复后，下一次判定按常规顺序写入。停顿超过 5 秒后，旧连接可能先吐出停顿之前的
  旧画面，所以应用会断开旧连接重新连接摄像头，只判定新连接的画面；
  推理返回时画面已超过 5 秒的结果也会丢弃。
- 连上后超过 5 秒才来第一帧，也会断开重连一次；重连后第一帧仍然迟到则接受，避免永远连不上。
  两帧间隔经常超过 5 秒的视频源会反复重连，不适用。
- 计时从收到画面开始。停顿不到 5 秒就断开时，解码器仍可能吐出一帧旧画面，
  所以从画面卡住到清零，最长约 10 秒。
- 摄像头如果不断重复发送同一幅画面，应用会当成正常画面，不会清零。
- 摄像头断开后，应用保持运行并自动重连，Modbus 端口一直可读。连接没断但 30 秒没有数据时也会重连。

## 客户端只读

写线圈或寄存器的请求返回异常码 1（ILLEGAL FUNCTION），只有应用自己能写。

## 判定码与 MQTT 的对应

| HR 11 | `dimension.measurements[].status` | 含义 |
|---|---|---|
| 0 | `ok` | 在公差带内 |
| 1 | `undersize` | 偏差为负且超出公差 |
| 2 | `oversize` | 偏差为正且超出公差 |
| 3 | `not_found` | ROI 里没找到够大的轮廓 |
| 4 | `uncalibrated` | 标定物没找到 / 没配标定段 |

参考实现与单测：`core-py/core_inspection/modbus_map.py`、`tests/test_modbus_map.py`。
