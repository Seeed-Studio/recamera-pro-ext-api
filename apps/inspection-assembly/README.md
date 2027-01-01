# Assembly Inspection

[中文](#中文)

Detects six kinds of PCB defects on the camera and reports OK or NG over MQTT and Modbus TCP.

## Modbus coils

| Coil 0 (NG) | Coil 1 (OK) | Meaning |
|---|---|---|
| 1 | 0 | NG |
| 0 | 1 | OK |
| 0 | 0 | No valid result, for example before the first frame. **Not a pass** |

- Release a part only when coil 1 is 1. Do not infer a pass from coil 0 being 0, and treat a failed read as no result.
- If frames stop arriving, the coils keep the last verdict. The heartbeat in HR 6 and HR 7 keeps counting, so it does not
  show that frames have stopped.

The full register map is in [contracts/MODBUS.md](contracts/MODBUS.md) (Chinese).

## Release notes

### 0.1.6

- **Check your PLC wiring if you followed the Modbus text in the app settings of 0.1.4 or earlier.** That text had the two
  coils swapped. Wired that way, a PLC passes defective parts and rejects good ones.
- The correct meaning is coil 0 = NG, coil 1 = OK. The output itself has not changed in any version. A PLC wired from
  `contracts/MODBUS.md` needs no change.
- To check: put a known defective board in view. Coil 0 must read 1 and the PLC must reject the board.

## 中文

在摄像头上检测六类 PCB 缺陷，通过 MQTT 和 Modbus TCP 输出 OK 或 NG。

### Modbus 线圈

| 线圈 0（NG） | 线圈 1（OK） | 含义 |
|---|---|---|
| 1 | 0 | 不合格 |
| 0 | 1 | 合格 |
| 0 | 0 | 没有有效结果，例如第一帧还没处理完。**不能当合格** |

- 只在线圈 1 为 1 时放行。不要用线圈 0 为 0 推断合格，读取失败也按没有结果处理。
- 画面中断时，线圈会停在最后一次判定。HR 6、HR 7 的心跳仍会递增，不能用来判断画面是否中断。

完整寄存器表见 [contracts/MODBUS.md](contracts/MODBUS.md)。

### 更新说明

#### 0.1.6

- **如果按 0.1.4 或更早版本应用设置里的 Modbus 说明接过 PLC，请检查接线。** 旧说明把两个线圈写反了，照着接会放行不合格品、剔除合格品。
- 正确含义是线圈 0 = NG、线圈 1 = OK。各版本的实际输出没有变，按 `contracts/MODBUS.md` 接线的 PLC 不用改。
- 检查方法：把一块已知有缺陷的板放进画面，线圈 0 应为 1，PLC 应剔除这块板。
