# Surface Inspection

[中文](#中文)

Finds surface defects on the camera and reports OK or NG over MQTT and Modbus TCP.

**No model is included. Add one first**; see [Adding a model](#adding-a-model). Until then the app starts, but gives no
result: both coils are 0, and nothing is sent over MQTT. **View results** shows the picture, so you can already aim the
camera, and says what to do next.

It uses the same program as [Assembly Inspection](../inspection-assembly/README.md). That page has the details on results,
external cameras and limits.

## Modbus coils

| Coil 0 (NG) | Coil 1 (OK) | Meaning |
|---|---|---|
| 1 | 0 | NG |
| 0 | 1 | OK |
| 0 | 0 | No valid result. **Not a pass** |

- Release a part only when coil 1 is 1. Do not infer a pass from coil 0 being 0, and treat a failed read as no result.
- Both coils are 0 without a model, before the first verdict, and after 5 seconds without a new one.
- HR 12 is 1 while the verdict is valid. Programs that read only registers must check it.

The full register map is in [contracts/MODBUS.md](../inspection-assembly/contracts/MODBUS.md) (Chinese).

## Run one inspection app at a time

Assembly Inspection and Surface Inspection both use port 502. The firmware lets them run at the same time, but the PLC then
reads only the app that was started first. The registers do not show which app that is.

- Before you start one of them, stop the other one.
- The app that does not get the port keeps running. Its card shows a red message. **View results** says
  `port 502 in use, not on the PLC` in the picture and, below it, what to do. It then shows neither OK nor NG. MQTT still sends its results.
- After you stop the other app, this one takes over the port within a few seconds. Both coils are 0 until its first result.

## Adding a model

You need firmware V1.3.4 or later and two files for the model: an `.rknn` and its `.json`. All steps are in the web console
of the camera.

1. On the card of the app, select **Workflow models**, then **Upload model**, then **Advanced import**.
2. Set **Model source** to **Import RKNN**.
3. Enter a **Workflow model ID**, for example `steel/1`. Use a new ID for every model.
4. Choose the `.json` under **Model configuration (model.json)** and the `.rknn` under **Model file**, and select
   **Prepare model**. Wait until the model is listed.
5. Close the window. Open **Configure > Runtime**, enter the same ID in **Uploaded model**, and save.
6. If the app is not running, select **Start**, or **Retry** if it failed.
7. Open **View results**. Below the picture, check the name of the model and the classes it can find. The app runs any model
   in the right format, and cannot tell whether it fits your product.
8. Put a part with a known defect in the picture: coil 0 must read 1. Then a good part: coil 1 must read 1. A model that was
   converted wrongly can find nothing at all and judge every part OK. The app cannot tell this from good parts.

Changing, removing and recovering models works as in
[Assembly Inspection](../inspection-assembly/README.md#using-your-own-model), with one difference: if **Uploaded model** is
empty, this app gives no result. Uninstalling the app does not delete the models; remove them first.

### The steel model

The model for steel strip (crazing, inclusion, patches, pitted surface, rolled-in scale, scratches) is **for validation
only**. It is trained on NEU-DET, for which no formal licence was found. Use it to check the camera, PLC and MQTT link. Before
commercial use, replace it with a model trained on images from your own line.

Measured with the INT8 model in the RV1126B simulator on a PC, not on a camera, at the default score of 0.35: 7 of 520
pictures with defects were judged OK, 6 of them with crazing. How often it fails good steel is not known, because the data has
no pictures without defects. Of 225 cutouts without a marked defect, 78 were judged NG; many of those do show unmarked flaws.

### Your own model

Convert it with `platforms/rknn/export_recamera_model.py` of the edge-inspection-assembly repository. It writes both files.
The classes and the input size come from the model. Adjust **Frozen defect score** to your own pictures.

## Limits

- **Turn off the time and other text on the picture** in **OSD Settings**. With text on it, a covered lens may still be judged OK.
- **No part in the picture can be judged OK**, for example only the conveyor. The line has to make sure that a part is there.
- A lens that is only partly covered, and blurred or badly aimed pictures, can be judged OK.
- **A smooth, even surface can get no result**, and both coils are 0. The check for covered lenses needs some contrast in
  the picture. In our test 30 of 225 smooth steel cutouts got no result; none of the 1,799 pictures with defects did. Try your
  own good parts first. Light from the side gives more contrast.
- **Do not use an external camera to release parts.** Some lost pictures are not noticed.
- On firmware V1.3.4 the card also shows **Edit workflows**. This app has no workflows, so the button only reports an error.

## Release notes

### 0.1.0

- First version.

## 中文

在摄像头上检测表面缺陷，通过 MQTT 和 Modbus TCP 输出 OK 或 NG。

**安装包不带模型，要先添加**，见[添加模型](#添加模型)。没有模型时应用可以启动，但没有结果：两个线圈都为 0，也不发 MQTT 消息。**查看结果**里能看到画面，可以先对准镜头，也会写明下一步怎么做。

它和[装配检测](../inspection-assembly/README.md#中文)用同一套程序。结果、外部摄像头和限制的细节见那一页。

### Modbus 线圈

| 线圈 0（NG） | 线圈 1（OK） | 含义 |
|---|---|---|
| 1 | 0 | 不合格 |
| 0 | 1 | 合格 |
| 0 | 0 | 没有有效结果。**不能当合格** |

- 只在线圈 1 为 1 时放行。不要用线圈 0 为 0 推断合格，读取失败也按没有结果处理。
- 没有模型、第一次判定之前，以及超过 5 秒没有新判定时，两个线圈都是 0。
- HR 12 为 1 表示判定有效，只读寄存器的程序必须检查它。

完整寄存器表见 [contracts/MODBUS.md](../inspection-assembly/contracts/MODBUS.md)。

### 同一时间只运行一个质检应用

“装配检测”和“表面质检”都用 502 端口。固件允许两个同时运行，但 PLC 只能读到先启动的那个，而且从寄存器看不出是哪一个。

- 启动其中一个之前，先停止另一个。
- 没有拿到端口的应用会继续运行，卡片上显示红色提示。**查看结果**的画面上写着 `port 502 in use, not on the PLC`，下方写明怎么处理，这时不显示合格或不合格。MQTT 仍会发送它的结果。
- 停止另一个应用后，这个应用几秒内会接管端口。第一个结果出来之前，两个线圈都为 0。

### 添加模型

相机固件需为 V1.3.4 或更高版本。模型有两个文件：`.rknn` 和对应的 `.json`。下面的步骤都在相机的网页上完成。

1. 在应用卡片上点**工作流模型**，再点**上传模型**，再点**高级导入**。
2. **模型来源**选**导入 RKNN**。
3. 填写**工作流模型 ID**，例如 `steel/1`。每个模型用不同的 ID。
4. **模型配置（model.json）**选 `.json`，**模型文件**选 `.rknn`，点**准备模型**，等模型出现在列表里。
5. 关闭窗口。打开**配置 → 运行时**，在**已上传的模型**里填写同一个 ID 并保存。
6. 应用没有运行时点**启动**，启动失败过则点**重试**。
7. 打开**查看结果**，核对画面下方的模型名称和它能识别的类别。只要格式正确，应用就会运行，它分不清模型适不适合你的产品。
8. 把一件已知有缺陷的工件放进画面，线圈 0 应为 1；再换一件合格的，线圈 1 应为 1。转换出错的模型可能什么都检不出，把每件都判为合格，应用分不清这和真的没有缺陷。

更换、删除和恢复模型的方法与[装配检测](../inspection-assembly/README.md#使用自己的模型)相同，只有一点不同：**已上传的模型**为空时，本应用不给结果。卸载应用不会删除模型，请先删除模型再卸载。

#### 带钢模型

带钢模型（龟裂、夹杂、斑块、麻点、压入氧化皮、划痕）**仅供验证**。它用 NEU-DET 训练，该数据集未查到正式许可。可用来验证相机、PLC 和 MQTT 链路；商用前需换成用自有产线图像训练的模型。

用 INT8 模型在电脑上的 RV1126B 模拟器里测，没有在相机上测，阈值为默认的 0.35：520 张有缺陷的图里有 7 张被判为合格，其中 6 张是龟裂。合格钢材的误判率还不知道，因为数据里没有无缺陷的图。从图上裁下 225 块没有标注缺陷的区域，其中 78 块被判为不合格，不少确实有漏标的瑕疵。

#### 自己的模型

用 edge-inspection-assembly 仓库的 `platforms/rknn/export_recamera_model.py` 转换，会生成上面两个文件。类别和输入尺寸取自模型。请按自己的画面调整**缺陷冻结阈值**。

### 限制

- **请在 OSD设置里关掉画面上的时间等文字。**有文字时，盖住镜头也可能判为合格。
- **画面里没有工件时，可能判为合格**，例如只有传送带。有没有工件，要由产线确认。
- 镜头只遮住一部分，或画面模糊、没对准时，可能判为合格。
- **光滑均匀的表面可能没有结果**，两个线圈都为 0。检查镜头是否被盖住时，要求画面有一定的明暗变化。实测 225 张光滑钢面的局部图里有 30 张没有结果，1799 张有缺陷的图都有结果。请先用自己的合格品试。从侧面打光可以增加明暗变化。
- **不要用外部摄像头控制放行。**有些丢失的画面发现不了。
- 固件 V1.3.4 上，应用卡片还会显示**编辑工作流**。本应用没有工作流，点它只会报错。

### 更新说明

#### 0.1.0

- 第一个版本。
