# reCamera Pro v1.6.4

本版只改两处：**face-analysis 应用的属性准确度**，以及它依赖的 **kit 运行时**。
固件（`rkipc` / `entry.cgi`）、appmgr、前端一行未动。

---

## 一、本版改了什么

### face-analysis 0.1.0 → 0.2.0

五条流水线修复，全部与模型无关（三个 `.rknn` 未更换）：

1. **跨帧投票**。属性结论改为该 track 多帧累积概率的 argmax，不再是单帧 argmax。
   `*_confidence` 语义随之变为**票份额**（获胜标签占累积概率质量的比例），不是单帧 softmax。
2. **情绪按身份缓存**。旧实现按「检测分排序后的列表下标」缓存情绪，`emotion_interval > 1`
   且排序变化时会把 A 的情绪发给 B。现按 `track_id`。
3. **客群直方图按人计数**。每个 track 只折入一次（证据首次 stable 时）。
   `demographics.faces` 现在是**唯一人数**；旧的 dwell 加权数保留为新字段 `face_frames`。
4. **质量门控**。人脸框短边小于 `min_face_px`（默认 64，原图像素）的脸不跑属性分类，
   带 `gated: true` 且属性为 null，且不消耗推理。
5. **隐私标记补全**。`blur` 现在打给**每一个**检测，不再只给 top-K —— 旧实现下
   第 `max_faces + 1` 张及以后的脸没有 blur 标记。

**`crop_pad` 默认值 0.15 → -0.05**（负值 = 比检测框更紧）。这是实测值：在 1942 张
FairFace val 上、走与设备完全相同的裁剪几何做的扫描，峰值在 -0.05。相对旧默认值
0.15，race +7.6pt / age +9.3pt / gender +2.8pt。零推理开销变化。

### kit

新增 `kit/logic/attributes.py`（质量门控 / 按 track 累积概率投票 / 每人只计一次）；
`kit/logic/tracker.py` 的 `Track` 新增 `det_index` 字段（检测下标 → track 的映射）；
`kit/runtime/postprocess/classify.py` 的 softmax 与各 decoder 新增可选 `temperature`
参数（默认 1.0，与旧行为逐位相同）；`kit/events.py` 的 `face_attributes()` 新增
`track_id` / `gated` / `stable` / `evidence_frames` 字段。

---

## 二、升级顺序（重要）

**face-analysis 0.2.0 必须配 v1.6.4 的 kit。** 它 import `kit.logic.attributes`，
该模块在 v1.6.3 及更早的 kit 里不存在，装在旧 kit 上会在模块导入阶段
`ModuleNotFoundError` 直接崩溃。

所以顺序必须是：

```
先升 kit（本目录的 recamera-ext-kit-v1.6.4.tar.gz 或 deploy-app.sh）
再从应用中心升 face-analysis 到 0.2.0
```

**本版起这条顺序由代码强制。** v1.6.3 及更早，manifest 里的 `"kit": ">=..."`
只是声明，没有任何代码读它 —— 装错顺序不会有任何提示，应用只是启动即崩。
本版新增：

- `kit/__init__.py` 有了 `__version__`（由 `build-release.sh --version` 在打包时
  写回，所以发出去的 kit 与它所在的 tar 版本号不可能对不上）；
- appmgr 新增 `kitversion.py`，在 `installer.inspect()` 里校验 `manifest.kit`，
  **不满足则拒绝安装**（在解包之前），并给出可执行的提示：

  ```
  this app needs kit >=1.6.4, but the installed kit does not report a version,
  which means it predates kit 1.6.4. Install the kit from release v1.6.4 or
  newer (recamera-ext-kit-v1.6.4.tar.gz), then install this app.
  ```

- 旧 kit 没有 `__version__` 可读。闸门把"读不到版本"判定为"早于 1.6.4"，
  但**只对要求 ≥1.6.4 的 app 生效**：v1.6.3 之前发布的 app 一律声明
  `">=0.1.0"`，那类约束在 kit 有版本号之前本就无从校验，继续放行 ——
  否则会把还没升级的设备上的应用中心整个卡死。

---

## 三、与 v1.6.3 的产物差异

| 文件 | 相对 v1.6.3 | 说明 |
|------|------|------|
| `recamera-ext-kit-v1.6.4.tar.gz` | **不同** | kit 本体变更 + 新增 `__version__` |
| `recamera-ext-api-v1.6.4.tar` | 不同 | **不含 kit**；差异仅来自 `MANIFEST.txt` / `README.md` 里的版本串写回。`rkipc` / `entry.cgi` 逐字节同源，从 v1.6.3 的 tar 解出 |
| `apps-v1.6.4.tar.gz` | **不同**（md5 `0a0bcde8…`） | 仅 face-analysis 的 `app.py` / `manifest.json` 变化 |
| `appmgr-v1.6.4.tar.gz` | **不同**（md5 `8bcb2c54…`） | 新增 kit 兼容性闸门 + `/list` 透出 `kit_version`（见第二节） |
| `frontend-v1.6.4.tar.gz` | **相同**（md5 `6a487491…`） | 前端未改，v1.6.3 那份的逐字节拷贝 |
| `voice-runtime-1.0.0.tar.gz` | **相同**（md5 `ace48a68…`） | 未改 |
| `gst-hwcodec-1.0.0.tar.gz` | **相同**（md5 `8e6d286f…`） | 未改 |
| `S94appmgr` / `ext_appmgr.conf` | **相同** | 未改 |
| `deploy-app.sh` / `deploy-firmware.sh` | 不同 | 仅 `VER=1.6.4`（`deploy-app.sh` 另修正了头注释里残留的 "v1.6.2"） |

> 本仓没有 `web/` 构建目录，前端无法从源重建。前端本版未改，
> `frontend-v1.6.4.tar.gz` 是 `release/v1.6.3/frontend-v1.6.3.tar.gz` 的逐字节拷贝
> （解包后重新走 `build-packages.py` 复现出同一 md5 `6a487491…`）。
> 前端没改时部署可以直接 `--skip-frontend`。

---

## 四、目录内容

| 文件 | 内容 | 部署目标 |
|------|------|----------|
| `recamera-ext-api-v1.6.4.tar` | 固件 sideload 包：patched `rkipc` + `entry.cgi` + SDK + `wheels/` | `/oem`（持久，OTA 会还原）+ `/userdata/rknnenv` |
| `recamera-ext-kit-v1.6.4.tar.gz` | kit 分享包：`kit/` + `sdk/` + `examples/` + `wheels/` + `INSTALL.sh` | `/userdata/local/kit`、`/userdata/sdk`、`/userdata/rknnenv` |
| `appmgr-v1.6.4.tar.gz` | App Center 管理器全部代码，含签名公钥 `keys/` | `/userdata/local/appmgr` |
| `frontend-v1.6.4.tar.gz` | 前端 web bundle | `/oem/usr/www` |
| `apps-v1.6.4.tar.gz` | 9 个 app 的 `manifest.json` + `app.py`（+ 小配置）。**不含大模型** —— `deploy-app.sh` 默认**不推**它 | `/userdata/local/apps`（仅 `--with-apps`） |
| `voice-runtime-1.0.0.tar.gz` | 音频 app 的按需运行时（~18MB wheels） | 按需，装声明 `audio` 能力的 app 时 |
| `gst-hwcodec-1.0.0.tar.gz` | 硬编解码 `.so` | `/userdata/lib` |
| `S94appmgr` / `ext_appmgr.conf` | 开机启动脚本 / nginx 边缘配置 | `/etc/init.d`、nginx conf.d |

---

## 五、产物 md5

| 文件 | 大小 (B) | md5 | 相对 v1.6.3 |
|------|------|------|------|
| `appmgr-v1.6.4.tar.gz` | 68964 | `8bcb2c54207b086c6797ddf8316b260c` | 不同 |
| `apps-v1.6.4.tar.gz` | 993511 | `0a0bcde83a1c8c5c8aa2b69bcb76b90f` | 不同 |
| `deploy-app.sh` | 21613 | `e6b5a40043f60af1931e3c11960908ca` | 不同 |
| `deploy-firmware.sh` | 5469 | `402a8231d77144787af92bf079c8b5a9` | 不同 |
| `ext_appmgr.conf` | 4849 | `c5e0131966b85bfce8e614afd0a55577` | **相同** |
| `frontend-v1.6.4.tar.gz` | 36757262 | `6a48749108747c6bed59a06fef55965e` | **相同** |
| `gst-hwcodec-1.0.0.tar.gz` | 425137 | `8e6d286fac58a5b366e8fdd1709b212f` | **相同** |
| `recamera-ext-api-v1.6.4.tar` | 18708480 | `27f46719a53c8e4c6749adf47488c4b7` | 不同 |
| `recamera-ext-kit-v1.6.4.tar.gz` | 2244096 | `91e7a2d7ea1406d27f156d5c59d40806` | 不同 |
| `S94appmgr` | 8116 | `e49fcf81c715e827daeed10475f0a5b4` | **相同** |
| `voice-runtime-1.0.0.tar.gz` | 18856604 | `ace48a688d41a3fc6b852a0f14ddad8d` | **相同** |

内含固件二进制（从 v1.6.3 的 tar 解出，逐字节同源）：
`rkipc` md5 `f683352a9d062a05a3df1f8df22d7d53`、`entry.cgi` md5 `75a693c87c317a49c37c4dddb6b9ac7a`。

---

## 六、重新打包（可选，确定性）

```bash
# ext-api / ext-kit（rkipc/entry.cgi 从 v1.6.3 的 tar 里解出，逐字节同源）
mkdir -p /tmp/fw && tar xf release/v1.6.3/recamera-ext-api-v1.6.3.tar ./rkipc ./entry.cgi -C /tmp/fw
release/build-release.sh --rkipc /tmp/fw/rkipc --entry-cgi /tmp/fw/entry.cgi --version 1.6.4

# appmgr / apps / frontend（同输入→同 md5；前端未改，解上一版 tar 当 build 目录即可复现）
mkdir -p /tmp/fe && tar xzf release/v1.6.3/frontend-v1.6.3.tar.gz -C /tmp/fe
python3 release/deploy/build-packages.py --frontend /tmp/fe --version 1.6.4 --out release/v1.6.4
```

---

## 七、准确度数据出处

`crop_pad` 的取值、以及"对齐是负收益"的结论，来自
`model_conversion/recamera_fairface/eval/` 的离线评测（FairFace val 抽样 n=2000
seed=42，可比子集 1942，非配对 1σ 噪声 ±1.04pt）。完整表格与混淆矩阵见
`docs/guide/face-attribute-accuracy.md`。

需注意：该评测在 float ONNX 上进行，**未包含设备端 RKNN 量化的影响**。
