# Assembly Inspection

[中文](#中文)

Detects six kinds of PCB defects on the camera and reports OK or NG over MQTT and Modbus TCP.

## Modbus coils

| Coil 0 (NG) | Coil 1 (OK) | Meaning |
|---|---|---|
| 1 | 0 | NG |
| 0 | 1 | OK |
| 0 | 0 | No valid result. **Not a pass** |

- Release a part only when coil 1 is 1. Do not infer a pass from coil 0 being 0, and treat a failed read as no result.
- Both coils are 0 before the first verdict, and after 5 seconds without a new one: the picture stopped or inference is
  stuck. If the picture freezes and the connection drops just before that limit, it can take about 10 seconds. A camera
  that keeps sending the same picture is not detected.
- The heartbeat in HR 6 and HR 7 only shows that the app is running. HR 12 is 1 while the verdict is valid. Programs that
  read only registers must check HR 12, because HR 0-5 and 8-11 keep the last verdict.
- Clients can only read. Writes get a Modbus exception.

The full register map is in [contracts/MODBUS.md](contracts/MODBUS.md) (Chinese).

## Using your own model

The app runs its bundled model unless another one is selected. From 0.1.7 on, a model can be pushed from the SenseCraft
desktop app (Devices, Push Model & Config). It needs firmware V1.3.4 or later.

- Convert the model with `platforms/rknn/export_recamera_model.py` of the edge-inspection-assembly repository. It writes an
  `.rknn` and a `.json` description with the classes, the input size and the hashes. Push both together.
- The camera keeps up to four pushed models. The setting **Uploaded model** holds the ID of the one in use. Enter an earlier
  ID to go back to it, or clear the field for the bundled model. The app restarts, and both coils are 0 until the first result.
- If the model cannot be loaded or has another output format, the app does not start. It does not fall back to the bundled
  model by itself. To recover, open **Configure > Runtime**, clear **Uploaded model**, save, and select **Retry** on the
  app card.
- The reason is under **Details** on the app card. After three automatic restarts the card only says
  `restart budget exhausted`; select **Retry** once to see the reason again.
- Models are not signed. Only push models from a source you trust.

On firmware V1.3.4 the card of the app also shows **Edit workflow** and a model list. This app has no workflows, so the
first button only reports an error.

### View results

**View results** on the app card shows the picture of the latest verdict, with the result and the time it was taken, up to
twice a second. After 5 seconds without a new verdict it shows "No new picture" and the time of the last one.

## Release notes

### 0.1.7

- The app can run models pushed from the SenseCraft desktop app. Classes and input size come from the model.
- The app reports that it is ready only after the model has run once. Before, it did so with a broken model too.
- The setting **Status port** can no longer be 0, because the App Center reads the app through it. The port stays closed to
  the network. A value saved before is not taken over; the default is 8129.
- With an external camera as the frame source, if the first picture takes more than 5 seconds after connecting, the app
  skips the old pictures that piled up, for twice the time it waited. Both coils are 0 meanwhile. Before, when this
  happened twice in a row, old pictures could be judged OK.
- **View results** shows the inspected picture with the result and the time.
- If a pushed model cannot be used, the details on the app card give the reason and how to recover.
- The app no longer starts with a network address other than RTSP, such as `http://`, as the frame source. The log gives
  the reason.

### 0.1.6

Version 0.1.4 and earlier have two problems that can make a PLC pass defective parts:

1. **The Modbus text in the app settings had the two coils swapped.** The correct meaning is coil 0 = NG, coil 1 = OK.
   This has not changed in any version, and a PLC wired from `contracts/MODBUS.md` is wired correctly. If you followed
   the settings text, check the wiring: with a known defective board in view, coil 0 must read 1 and the PLC must reject
   the board.
2. **The last verdict stayed on the coils when the picture froze or inference got stuck**, so OK could stay on for as
   long as that lasted.

What the PLC sees after the upgrade:

- Both coils go to 0 after 5 seconds without a new verdict. Make sure the PLC does not pass parts in that state.
- HR 12 is new: 1 while the verdict is valid. HR 0-11 are unchanged, and the heartbeat still runs without new verdicts.
- When the camera stream drops, the app stays on and reconnects. It used to exit, and the PLC lost the connection.
- Old pictures that the decoder releases after an interruption are no longer judged.
- Writing coils or registers now returns an exception. Remove such writes from the PLC program.

Good to know:

- To go back from 0.1.6 to 0.1.4, uninstall the app first. Settings are kept. Installing an older version directly over
  0.1.6 is refused. The store lists only the newest version, so download the
  [0.1.4 package](https://sensecraft-statics.seeed.cc/solution-app/recamera_pro/packages/inspection-assembly-0.1.4-arm64.tar.gz)
  and upload it in the App Center. It may show a warning that the file is not signed. 0.1.4 still has both problems above.
- If the Modbus port is already in use, the start action still reports success and the app fails shortly after. Check the
  app status after starting; the app log gives the reason.

Until you upgrade:

- Treat a failed read, or a heartbeat (HR 6 and HR 7) that stops, as no result. **This does not detect a frozen picture:
  the heartbeat keeps running and no Modbus register shows it.**
- If you use MQTT, treat 5 seconds without a new result message as no result.
- Without MQTT, do not use the OK coil alone to pass parts.

## 中文

在摄像头上检测六类 PCB 缺陷，通过 MQTT 和 Modbus TCP 输出 OK 或 NG。

### Modbus 线圈

| 线圈 0（NG） | 线圈 1（OK） | 含义 |
|---|---|---|
| 1 | 0 | 不合格 |
| 0 | 1 | 合格 |
| 0 | 0 | 没有有效结果。**不能当合格** |

- 只在线圈 1 为 1 时放行。不要用线圈 0 为 0 推断合格，读取失败也按没有结果处理。
- 第一次判定之前，以及超过 5 秒没有新判定（画面中断或推理卡住）时，两个线圈都是 0。如果画面卡住后、快到 5 秒时连接才断开，最长约 10 秒清零。摄像头不断重复发送同一幅画面时检测不到。
- HR 6、HR 7 的心跳只说明应用在运行。HR 12 为 1 表示判定有效。HR 0–5、8–11 会保留最后一次判定，只读寄存器的程序必须检查 HR 12。
- PLC 只能读，写入会收到 Modbus 异常响应。

完整寄存器表见 [contracts/MODBUS.md](contracts/MODBUS.md)。

### 使用自己的模型

没有选择其他模型时，应用使用随包模型。从 0.1.7 起，可以从 SenseCraft 桌面应用推送模型（设备管理 → 推送模型与配置）。相机固件需为 V1.3.4 或更高版本。

- 用 edge-inspection-assembly 仓库的 `platforms/rknn/export_recamera_model.py` 转换模型。它生成 `.rknn` 和一份 `.json` 说明（类别、输入尺寸、哈希），推送时两个一起选。
- 相机最多保留 4 个推送的模型。设置项**已上传的模型**保存正在使用的模型 ID。填回以前的 ID 就能换回去，清空则使用随包模型。应用会重启，第一个结果出来之前两个线圈都为 0。
- 模型加载失败或输出格式不符时，应用不会启动，也不会自动改用随包模型。恢复办法：打开**配置 → 运行时**，清空**已上传的模型**并保存，再点应用卡片上的**重试**。
- 应用卡片的**详情**里有失败原因。相机自动重试 3 次后，卡片只显示 `restart budget exhausted`，点一次**重试**就能再看到原因。
- 模型没有签名，只推送可信来源的模型。

固件 V1.3.4 上，应用卡片还会显示**编辑工作流**和模型列表。本应用没有工作流，点前一个按钮只会报错。

### 查看结果

应用卡片上的**查看结果**显示最近一次判定的画面，带结论和拍摄时间，每秒最多更新 2 次。超过 5 秒没有新判定时，显示“没有新画面”和上一张画面的时间。

### 更新说明

#### 0.1.7

- 可以使用从 SenseCraft 桌面应用推送的模型，类别和输入尺寸取自模型。
- 模型推理成功一次后才报告“就绪”。以前模型损坏时也会先报就绪。
- 设置项**状态端口**不能再填 0，应用中心要通过它读取应用状态。该端口仍然不对网络开放。以前保存的值不会沿用，默认 8129。
- 取帧地址是外部摄像头时，如果连接后超过 5 秒才有画面，应用会跳过积压的旧画面，跳过的时间是等待时间的两倍。这段时间两个线圈都为 0。以前连续两次这样时，旧画面可能被判为合格。
- **查看结果**里可以看到检测画面、结论和拍摄时间。
- 推送的模型不能用时，应用卡片的详情会写明原因和恢复办法。
- 取帧地址填 `http://` 等非 RTSP 的网络地址时，应用不再启动，日志会写明原因。

#### 0.1.6

0.1.4 及更早版本有两个问题，都可能让 PLC 放行不合格品：

1. **应用设置里的 Modbus 说明把两个线圈写反了。** 正确含义是线圈 0 = NG、线圈 1 = OK，各版本都没有变过，按 `contracts/MODBUS.md` 接的线是对的。如果按设置说明接过 PLC，请检查接线：把一块已知有缺陷的板放进画面，线圈 0 应为 1，PLC 应剔除这块板。
2. **画面卡住或推理卡住时，线圈停在最后一次判定**，合格信号会一直保持到恢复为止。

升级后 PLC 会看到的变化：

- 超过 5 秒没有新判定，两个线圈都变 0。请确认 PLC 在这种状态下不放行。
- 新增 HR 12，为 1 表示判定有效。HR 0–11 没有变，没有新判定时心跳仍会递增。
- 摄像头断流后应用保持运行并自动重连。以前应用会退出，PLC 连接断开。
- 中断之后解码器吐出的旧画面不再参与判定。
- 写线圈或寄存器会收到异常响应，请去掉 PLC 程序里的写操作。

其他说明：

- 从 0.1.6 退回 0.1.4：需要先卸载，设置会保留；直接在 0.1.6 上安装旧版会被拒绝。商店只提供最新版，请下载 [0.1.4 安装包](https://sensecraft-statics.seeed.cc/solution-app/recamera_pro/packages/inspection-assembly-0.1.4-arm64.tar.gz)，在应用中心上传安装，可能会提示安装包没有签名。0.1.4 仍有上面两个问题。
- Modbus 端口被占用时，启动操作仍返回成功，应用随后才失败。启动后请查看应用状态，原因在应用日志里。

升级之前的临时办法：

- 读取失败，或心跳（HR 6、HR 7）停止变化，都按没有结果处理。**这样查不出画面卡住：心跳仍会递增，也没有别的 Modbus 寄存器能反映。**
- 用了 MQTT 的，超过 5 秒没有收到新的结果消息，按没有结果处理。
- 没有 MQTT 的，不要只凭 OK 线圈放行。
