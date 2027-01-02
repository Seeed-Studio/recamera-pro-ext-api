# Industrial Inspection

[中文](#中文)

Finds defects on a part with a model of your choice and reports OK or NG over MQTT and Modbus TCP. One app for circuit boards,
surfaces and your own products. It was called Assembly Inspection before 0.1.8.

**Choose a model first**; see [Choosing a model](#choosing-a-model). Until then the app runs, but gives no result: both coils
are 0, and nothing is sent over MQTT. **View results** shows the picture, so you can already aim the camera.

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

## Choosing a model

Open **Configure > Runtime**, enter one of these in **Uploaded model**, and save. The app restarts.

| Model | Enter | What it is for |
|---|---|---|
| None | (empty) | No result, both coils are 0. This is how a new installation starts |
| Circuit board demo | `pcb-demo` | Built in. Only knows bare circuit boards without components. For trying out |
| Steel evaluation model | The ID you gave it | **For evaluation only.** Download and add it first, see below |
| Your own model | The ID you gave it | For production. Train it on pictures of your own parts |

The name of the model in use and the classes it can find are always shown below the picture and on the app card. **Check them
after every change.** The app runs any model in the right format and cannot tell whether it fits your product.

### Adding a model

You need firmware V1.3.4 or later and two files: an `.rknn` and its `.json`. In the web console of the camera:

1. On the card of the app, select **Workflow models**, then **Upload model**, then **Advanced import**.
2. Set **Model source** to **Import RKNN** and enter a **Workflow model ID**, for example `steel/1`. Use a new ID for every model.
3. Choose the `.json` under **Model configuration (model.json)** and the `.rknn` under **Model file**, and select **Prepare
   model**. Wait until the model is listed.
4. Enter the same ID in **Uploaded model** as described above.

The SenseCraft desktop app does all of this in one step (Devices, Push Model & Config).

### Steel evaluation model

For steel strip: crazing, inclusion, patches, pitted surface, rolled-in scale, scratches. Download both files:
[`.rknn`](https://sensecraft-statics.seeed.cc/solution-app/edge_inspection_surface/models/yolox_tiny_neu6.rv1126b.int8.rknn) and
[`.json`](https://sensecraft-statics.seeed.cc/solution-app/edge_inspection_surface/models/yolox_tiny_neu6.rv1126b.int8.json).

**Evaluation only. For commercial use, change to a model you trained yourself.** It is trained on NEU-DET, for which no formal
licence was found. Measured in the RV1126B simulator at a score of 0.35: 7 of 520 pictures with defects were judged OK, 6 of
them with crazing. How often it fails good steel is not known, because the data has no pictures without defects.

### Your own model

- Convert it with `platforms/rknn/export_recamera_model.py` of the edge-inspection-assembly repository. It writes the
  `.rknn` and the `.json` with the classes, the input size and the hashes.
- After every change of the model, first try a part with a known defect: coil 0 must read 1. A model that was converted
  wrongly can find nothing at all and judge every part OK. The app cannot tell this from good parts.
- The camera keeps up to four pushed models, but at most three of them fp16: a fourth one does not fit in the memory set
  aside for the app and is refused. INT8 models need less. The setting **Uploaded model** holds the ID of the one in use. Enter an earlier
  ID to go back to it, or clear the field for no model. The app restarts, and both coils are 0 until the first result.
- To delete a pushed model, stop the app, select **Workflow models** on its card, open
  **Model details** of the model, and select **Remove model**. If that
  model is the one in use, first clear **Uploaded model** or enter another ID; otherwise the app does not start. The
  desktop app can also remove all models that are not in use when it pushes a new one.
- **Uninstalling the app does not delete pushed models**, and they still take up storage. Delete them before you uninstall:
  the list is only on the card of the app. If it is already uninstalled, install 0.1.7 or later again to see them.
- If the model cannot be loaded or has another output format, the app does not start. It does not switch to another
  model by itself. To recover, open **Configure > Runtime**, clear **Uploaded model**, save, and select **Retry** on the
  app card.
- The reason is under **Details** on the app card. After three automatic restarts the card only says
  `restart budget exhausted`; select **Retry** once to see the reason again.
- Models are not signed. Only push models from a source you trust.

On firmware V1.3.4 the card of the app also shows **Edit workflows** and a model list. This app has no workflows, so the
first button only reports an error.

### View results

**View results** on the app card shows the picture of the latest verdict, with the result and the time it was taken, up to
twice a second. After 5 seconds without a new verdict it shows "No new picture", the time of the last one and, if known, the
reason.

### Waiting for a keyframe

After every start and reconnect, judging begins with the first keyframe of the video. After a start
both coils are 0 until then. After a reconnect they keep the last result for up to 5 seconds, then they are 0. This applies to the camera's own stream and to external cameras. If no keyframe arrives within 30
seconds, **View results** and the log say so, and the app connects again. Cameras that never send keyframes (intra refresh
only) cannot be used. The camera's own stream has a keyframe every 10 seconds, so the first result takes up to about that
long. If the connection begins in the middle of a keyframe, the app connects again and waits for the next one.

### Unusable pictures

If the picture is all black, white or grey, or the lens is completely covered, there is no result: both coils go to 0 at once, MQTT sends
`PENDING` with `pending_reason`, and **View results** shows `NO RESULT`. The limit is almost no contrast, or more than 97%
of the picture at one brightness. A board that is almost blank can also fall under it.

- **A smooth, even surface can get no result**, because this check needs some contrast. In our test 30 of 225 smooth steel
  cutouts got none; none of the 1,799 pictures with defects did. Light from the side gives more contrast.

These are not recognized and can still be judged OK:

- **No part in the picture**, for example only the conveyor. The line has to make sure that a part is there.
- **A covered lens, if the time or other text is on the picture.** Turn that off in **OSD Settings**.
- A lens that is not completely covered: a hand in front of it, light at the edges, or a dark corner.
- Blurred, badly aimed or partly garbled pictures.

## Using an external camera

By default **Frame source** is the camera's own stream, and no setting is needed. With an external RTSP camera:

- **Do not use an external camera to release parts.** If the network loses video data, the app reconnects. There is
  no new result until the next keyframe, and the coils keep the last one for up to 5 seconds. Two cases are not noticed: the camera itself leaves out pictures before it sends them,
  and, on average once in 65,536 losses, data is lost right after packet number 0. The pictures after that can be damaged
  up to the next keyframe and still be judged OK. The camera's own stream is
  checked in the same way. On a reCamera Pro it lost no data while the app read it normally or paused for up to 10
  seconds, but it did when reading was held up for longer. This was measured with little movement in the picture, not with
  much.
- Pictures that arrive more than 2.5 seconds late are not judged, and both coils are 0. If that lasts for about 6 seconds,
  the app reconnects. On a network that is too slow there may be no verdict at all.
- 5 seconds is not a hard limit for the age of a picture. With the default settings the worst case is about 7.5 seconds,
  after an outage when the bandwidth is then just too low.
- Set the keyframe interval of the camera to 1-2 seconds. The first result has to wait for a keyframe.
- If the picture size or format changes while the app runs, it reconnects. There is no new result until the next keyframe,
  and the coils keep the last one for up to 5 seconds.
- If the camera sends no usable video time, the app cannot check for late pictures, and **View results** shows
  `delay not checked` in the picture. Outages are still noticed, a slow network is not.
- If the app keeps reconnecting on a good network and a shorter keyframe interval does not help, turn off **Check for late
  pictures** under **Configure > Runtime**.

## Release notes

### 0.1.8

- The app is now called Industrial Inspection and is meant for every kind of part.
- **A new installation judges only after you have chosen a model.** Before, it used the circuit board model without asking.
- **After an update your model stays the same.** If you had not chosen one, the app goes on with the circuit board demo. About
  20 seconds after the first start it enters `pcb-demo` in **Uploaded model**.
- Clearing **Uploaded model** now always means no model and no result. **Model file** is no longer used: a path you had
  entered there is taken over into **Uploaded model** once, during the update.
- Uninstalling keeps the settings. If you install 0.1.8 again, it goes on with the model you had chosen. If you uninstall an
  earlier version and then install 0.1.8 instead of updating, and had not chosen a model, choose one.
- **Before you go back to 0.1.7, clear Uploaded model** if it holds `pcb-demo` or a path, and save. Then uninstall the app and
  install 0.1.7. Otherwise 0.1.7 does not start, because it does not know these entries. With the field empty, 0.1.7 uses the
  circuit board model.
- The name of the model and its classes are always shown in the results and on the app card.

### 0.1.7

- The app can run models pushed from the SenseCraft desktop app. Classes and input size come from the model.
- The app reports that it is ready only after the model has run once. Before, it did so with a broken model too.
- The setting **Status port** can no longer be 0, because the App Center reads the app through it. The port stays closed to
  the network. A value saved before is not taken over; the default is 8129.
- The app checks how late the pictures are; see **Using an external camera**. Before, on a slow or unstable network,
  pictures from more than ten seconds ago could be judged OK.
- The app reconnects when the network loses data of an external camera. Before, damaged pictures could be judged OK.
- Judging begins with the first keyframe, for the camera's own stream too. Before, with H.265, grey or garbled pictures
  right after connecting could be judged OK. The same could happen with H.264 cameras that split a picture into slices.
- All black, white or grey pictures give no result. Before, they were judged OK. MQTT messages can now have the
  verdict `PENDING` (version 2.1.0). Treat it as not inspected.
- The camera's own stream no longer repeats pictures to reach **Inference rate limit (fps)**. If it sends 6 pictures per second,
  there are 6 verdicts per second, and a number of consecutive frames counts real pictures.
- **View results** shows the inspected picture with the result and the time.
- A model whose output has invalid numbers counts as broken. Before, every picture was judged OK.
- The password of an external camera no longer appears in the app log. Logs written before still have it.
- If a pushed model cannot be used, the details on the app card give the reason and how to recover.
- The app no longer starts with a network address other than RTSP, such as `http://`, as the frame source. The log gives
  the reason.
- To go back to 0.1.6, uninstall the app first. Settings are kept. Installing 0.1.6 directly over 0.1.7 is refused.
  Pushed models stay on the camera; to delete them, do so before uninstalling.
- If you save settings while 0.1.6 is installed, the settings that are new in 0.1.7 are lost. After the next upgrade the
  app uses the bundled model again, and **Check for late pictures** is on. Enter the ID in **Uploaded model** again to go
  back to your model.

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

用你选定的模型检测工件上的缺陷，通过 MQTT 和 Modbus TCP 输出 OK 或 NG。电路板、表面和你自己的产品都用这一个应用。0.1.8 之前叫“装配检测”。

**要先选模型**，见[选择模型](#选择模型)。选定之前应用照常运行，但没有结果：两个线圈都为 0，也不发 MQTT 消息。**查看结果**里能看到画面，可以先对准镜头。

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

### 选择模型

打开**配置 → 运行时**，在**已上传的模型**里填写下面的一项并保存，应用会重启。

| 模型 | 填写 | 用途 |
|---|---|---|
| 不选 | （留空） | 没有结果，两个线圈都为 0。全新安装后就是这样 |
| 电路板演示模型 | `pcb-demo` | 内置，只认没装元件的裸电路板，供试用 |
| 钢材评估模型 | 添加时取的 ID | **仅供评估。**要先下载并添加，见下面 |
| 自己的模型 | 添加时取的 ID | 正式使用，用自己工件的图片训练 |

画面下方和应用卡片上一直显示当前模型的名称和它能识别的类别。**每次换模型后请核对。**只要格式正确，应用就会运行，它分不清模型适不适合你的产品。

#### 添加模型

相机固件需为 V1.3.4 或更高版本。模型有两个文件：`.rknn` 和对应的 `.json`。在相机的网页控制台里：

1. 在应用卡片上点**工作流模型**，再点**上传模型**，再点**高级导入**。
2. **模型来源**选**导入 RKNN**，填写**工作流模型 ID**，例如 `steel/1`。每个模型用不同的 ID。
3. **模型配置（model.json）**选 `.json`，**模型文件**选 `.rknn`，点**准备模型**，等模型出现在列表里。
4. 按上面的方法，在**已上传的模型**里填写同一个 ID。

用 SenseCraft 桌面应用可以一步完成（设备管理 → 推送模型与配置）。

#### 钢材评估模型

用于带钢：龟裂、夹杂、斑块、麻点、压入氧化皮、划痕。下载两个文件：[`.rknn`](https://sensecraft-statics.seeed.cc/solution-app/edge_inspection_surface/models/yolox_tiny_neu6.rv1126b.int8.rknn) 和 [`.json`](https://sensecraft-statics.seeed.cc/solution-app/edge_inspection_surface/models/yolox_tiny_neu6.rv1126b.int8.json)。

**仅供评估，商用请换自己训练的模型。**它用 NEU-DET 训练，该数据集未查到正式许可。在 RV1126B 模拟器里按 0.35 的阈值实测：520 张有缺陷的图里有 7 张被判为合格，其中 6 张是龟裂。合格钢材的误判率还不知道，因为数据里没有无缺陷的图。

#### 自己的模型

- 用 edge-inspection-assembly 仓库的 `platforms/rknn/export_recamera_model.py` 转换，它生成 `.rknn` 和 `.json`（类别、输入尺寸、哈希）。
- 每次换模型后，先用一件已知有缺陷的工件试一次，线圈 0 应为 1。转换出错的模型可能什么都检不出，把每件都判为合格，应用分不清这和真的没有缺陷。
- 相机最多保留 4 个推送的模型，其中 fp16 最多 3 个：第 4 个超出给应用预留的内存，会被拒绝。INT8 占用较少。设置项**已上传的模型**保存正在使用的模型 ID。填回以前的 ID 就能换回去，清空则不选模型。应用会重启，第一个结果出来之前两个线圈都为 0。
- 删除推送的模型：先停止应用，点应用卡片上的**工作流模型**，展开该模型的**模型详情**，再点**移除模型**。如果删的是正在使用的模型，要先清空**已上传的模型**或填另一个 ID，否则应用启动不了。桌面应用推送新模型时，也可以一并删除所有未使用的模型。
- **卸载应用不会删除推送的模型**，它们仍占用存储空间。请在卸载前删除，因为模型列表只在应用卡片上。已经卸载的，要重新安装 0.1.7 或更高版本才能看到它们。
- 模型加载失败或输出格式不符时，应用不会启动，也不会自动改用别的模型。恢复办法：打开**配置 → 运行时**，清空**已上传的模型**并保存，再点应用卡片上的**重试**。
- 应用卡片的**详情**里有失败原因。相机自动重试 3 次后，卡片只显示 `restart budget exhausted`，点一次**重试**就能再看到原因。
- 模型没有签名，只推送可信来源的模型。

固件 V1.3.4 上，应用卡片还会显示**编辑工作流**和模型列表。本应用没有工作流，点前一个按钮只会报错。

### 查看结果

应用卡片上的**查看结果**显示最近一次判定的画面，带结论和拍摄时间，每秒最多更新 2 次。超过 5 秒没有新判定时，显示“没有新画面”、上一张画面的时间，以及已知的原因（英文）。

### 等待关键帧

每次启动和重连后，都从视频的第一个关键帧开始判定。启动后在此之前两个线圈都为 0；重连后线圈最多保持上一次的结果 5 秒，然后为 0。相机自己的码流和外部摄像头都是这样。30 秒等不到关键帧时，**查看结果**和日志会写明，应用随后重新连接。从不发送关键帧的摄像头（只用逐行刷新）不能使用。相机自己的码流每 10 秒一个关键帧，所以第一个结果最慢约需 10 秒。如果连上时正好在一个关键帧中间，应用会重新连接，等下一个关键帧。

### 无效画面

画面全黑、全白、全灰或镜头完全遮住时，没有结果：两个线圈立即变为 0，MQTT 发送 `PENDING` 和 `pending_reason`，**查看结果**显示 `NO RESULT`。判断标准是几乎没有明暗变化，或 97% 以上的画面是同一个亮度。近乎空白的板子也可能被算进去。

- **光滑均匀的表面可能没有结果**，因为这项检查要求画面有一定的明暗变化。实测 225 张光滑钢面的局部图里有 30 张没有结果，1799 张有缺陷的图都有结果。从侧面打光可以增加明暗变化。

下面几种识别不了，仍可能判为合格：

- **画面里没有工件**，例如只有传送带。有没有工件，要由产线确认。
- **画面上有时间等文字时，盖住镜头。**请在 **OSD设置**里关掉。
- 镜头没有完全遮住：手挡在前面、边缘漏光、四角偏暗。
- 模糊、没对准或局部花屏的画面。

### 使用外部摄像头

**取帧地址**默认是相机自己的码流，不需要设置。改成外部 RTSP 摄像头时：

- **不要用外部摄像头控制放行。**网络丢了视频数据时，应用会重新连接。到下一个关键帧之前没有新结果，线圈最多保持上一次的结果 5 秒。有两种情况发现不了：摄像头自己在发送前丢掉了画面；正好在 0 号数据包之后丢了数据，平均每 65536 次丢包有一次。之后的画面可能是坏的，直到下一个关键帧，仍可能判为合格。相机自己的码流也这样检查。在 reCamera Pro 上实测，正常读取或停读 10 秒以内没有丢数据，停得更久时会丢。测的时候画面变化很小，变化大的情况没有测。
- 画面晚到超过 2.5 秒就不判定，两个线圈都为 0。持续约 6 秒降不下来会自动重连。网络太慢时，可能一直没有判定。
- 5 秒不是画面年龄的绝对上限。默认设置下最坏约 7.5 秒，出现在断网恢复后带宽又刚好不够的时候。
- 请把摄像头的关键帧间隔设为 1–2 秒。要等到关键帧才有第一个结果。
- 运行中画面的分辨率或格式变了，应用会重连。到下一个关键帧之前没有新结果，线圈最多保持上一次的结果 5 秒。
- 摄像头不提供可用的视频时间时，应用无法检查延迟，**查看结果**的画面上会写 `delay not checked`。断流仍能发现，网络变慢发现不了。
- 网络正常却反复重连，而且缩短关键帧间隔也没有用时，可以在**配置 → 运行时**关闭**检查画面延迟**。

### 更新说明

#### 0.1.8

- 应用改名为“工业质检”，适用于各种工件。
- **全新安装后，选定模型才开始判定。**以前不选也会使用电路板模型。
- **升级后模型保持不变。**以前没有选过模型的，继续使用电路板演示模型。第一次启动约 20 秒后，**已上传的模型**里会填上 `pcb-demo`。
- 清空**已上传的模型**，现在一律表示不选模型、没有结果。**模型文件**不再使用：以前在那里填过的路径，升级时会转到**已上传的模型**，只转一次。
- 卸载会保留设置。再次安装 0.1.8，会继续使用选过的模型。如果没有升级，而是先卸载旧版再安装 0.1.8，并且以前没有选过模型，就要选一个。
- **退回 0.1.7 之前，如果「已上传的模型」里是 `pcb-demo` 或一个路径，要先清空并保存**，再卸载应用，安装 0.1.7。否则 0.1.7 不认识这些内容，启动不了。清空后，0.1.7 使用电路板模型。
- 结果画面和应用卡片上一直显示模型名称和它能识别的类别。

#### 0.1.7

- 可以使用从 SenseCraft 桌面应用推送的模型，类别和输入尺寸取自模型。
- 模型推理成功一次后才报告“就绪”。以前模型损坏时也会先报就绪。
- 设置项**状态端口**不能再填 0，应用中心要通过它读取应用状态。该端口仍然不对网络开放。以前保存的值不会沿用，默认 8129。
- 应用会检查画面晚到多少，见**使用外部摄像头**。以前网络变慢或反复断开时，十几秒前的画面也可能被判为合格。
- 网络丢了外部摄像头的视频数据时，应用会重新连接。以前损坏的画面可能被判为合格。
- 从第一个关键帧开始判定，相机自己的码流也一样。以前用 H.265 时，刚连上的灰屏或花屏画面可能被判为合格；一帧分多个切片的 H.264 摄像头也有这种情况。
- 全黑、全白或全灰的画面不再判为合格，而是没有结果。MQTT 消息的结论可能是 `PENDING`（版本 2.1.0），请按没有检验处理。
- 相机自己的码流不再为了凑够**推理限速**而重复画面。码流每秒 6 帧，就每秒判定 6 次，连续帧数也按真实画面计算。
- **查看结果**里可以看到检测画面、结论和拍摄时间。
- 模型输出含无效数值时，按模型损坏处理。以前每张画面都会判为合格。
- 外部摄像头的密码不再出现在应用日志里。以前写下的日志里仍然有。
- 推送的模型不能用时，应用卡片的详情会写明原因和恢复办法。
- 取帧地址填 `http://` 等非 RTSP 的网络地址时，应用不再启动，日志会写明原因。
- 从 0.1.7 退回 0.1.6：需要先卸载，设置会保留；直接在 0.1.7 上安装 0.1.6 会被拒绝。推送的模型会留在相机上，要删除请在卸载前删。
- 在 0.1.6 上保存过设置的话，0.1.7 新增的设置会丢失。再升级后，应用改用随包模型，**检查画面延迟**为打开。要换回自己的模型，在**已上传的模型**里重新填写它的 ID。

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
