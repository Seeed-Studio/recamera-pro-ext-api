# reCamera Pro 应用开发与发版流程指南

> 本指南说明 reCamera Pro 应用从本地开发、测试到最终发布至应用商店的标准流程。
> 目前发版已接入 GitHub 自动化流水线，**开发者无需向运维申请云权限，也无需配置签名私钥**。

---

## 一、应用开发与本地测试

### 1. 目录结构规范
每个应用统一放置在 `apps/<app_id>/` 目录下：
```
apps/<app_id>/
├── manifest.json     # 必需：应用配置声明（Manifest v2）
├── app.py            # 必需：应用入口，继承 kit.app.App
├── icon.png          # 推荐：应用卡片图标（≤1MB，PNG/WebP/JPG）
└── models/           # 可选：随包分发的模型文件（*.rknn）
```

### 2. Manifest v2 规范模板
`manifest.json` 必须满足以下标准格式：
```json
{
  "manifest_version": 2,
  "id": "yolo-detector",
  "name": "YOLO Detector",
  "name_zh": "YOLO 目标检测",
  "version": "1.0.1",
  "type": "self-hosted",
  "entry": "app.py",
  "release": { "sequence": 1, "channel": "stable" },
  "compatibility": {
    "platform_profile": "rv1126b-linux-gnu-cp311-rknn232-v1",
    "arch": "aarch64",
    "python": "==3.11.*",
    "kit_api": ">=0.2,<1"
  },
  "icon": { "path": "icon.png", "media_type": "image/png" },
  "models": [
    { "id": "det", "file": "models/yolov8n.rknn", "task": "detect" }
  ],
  "resources": {
    "claims": ["camera.frames", "npu.rknn", "result.publish"]
  },
  "permissions": {
    "sdk": ["frames", "results"],
    "filesystem": { "read": ["app"], "write": ["appdata", "tmp"] },
    "network": { "listen": [], "outbound": [] }
  },
  "health": {
    "protocol": "kit-health-v1",
    "startup_timeout_sec": 30
  },
  "config_schema": {
    "revision": 1,
    "groups": []
  }
}
```

如果应用依赖特定 OTA 固件，在 `compatibility` 中添加可选字段 `firmware_version`。
例如 `"firmware_version": "==1.2.3"` 仅支持该版本，`"firmware_version": ">=1.2.0,<1.4.0"` 包含 1.2.0，排除 1.4.0。
商店在下载前展示要求，本地上传和商店安装都会按包内声明核验。设备从 `/etc/ota_version` 读取当前固件版本。
读不到版本或版本格式无法识别时，有固件要求的应用会被拦截。支持旧出厂固件的应用应省略此字段，后续发布也不要用它标记测试版本或推荐版本。
发布工具会把已声明的版本要求放在商店中英文描述开头，旧固件也能显示。已上架的受限应用可用原发布包重新运行 `market/packaging/publish_app.py`，相同版本和 SHA-256 只补发商店目录提示，设备刷新商店后生效。
使用 `recamera-pysdk` 的打包脚本时，可通过 `--sdk-root` 指向包含此字段的 SDK 仓库，让打包器按新版清单校验。
旧版 AppMgr 会将 `firmware_version` 判为未知字段并拒绝安装。发布受限应用时，支持范围内的设备也需要具备识别此字段的 AppMgr。

### 3. 模型与大资源文件（免上传 Git）
- **模型文件不随 Git 仓库提交**（`.gitignore` 已自动排除 `*.rknn` / `*.onnx` / `*.whl` 等大文件）。
- **云端模型池自动对齐**：CI 流水线打包时会自动从官方模型池拉取所需模型，开发者无需将模型提交到 Git。
- **自定义模型链接（可选）**：如果应用使用了外部自训练模型，可在 `manifest.json` 中配置 `"x-url"`（公网可直接下载的直链，支持 HuggingFace、GitHub Releases、自建 OSS 等）：
  ```json
  "models": [
    {
      "id": "det",
      "file": "models/my_model.rknn",
      "task": "detect",
      "x-url": "https://huggingface.co/my-org/my-model/resolve/main/my_model.rknn"
    }
  ]
  ```
- **本地快速同步**：若本地开发缺少模型，可一键同步：
  ```bash
  python3 market/packaging/fetch_assets.py apps/<app_id>
  ```

多 wheel 应用也使用同一下载、打包、发布流程。先在 `python.wheels` 和 `artifacts`
中完整声明每个文件的相对路径、SHA-256 和大小；不要提交等待专用脚本填充的空模板。
如果这些资源集中存放在一个 tar.gz 中，可以在 manifest 顶层声明：

```json
"x-asset-bundle": {
  "url": "https://example.com/immutable-runtime-assets.tar.gz",
  "sha256": "<归档文件的完整 SHA-256>",
  "size": 123456
}
```

声明该字段后，`fetch_assets.py` 从固定 HTTPS 归档获取所有缺失或损坏的资源，
不再逐文件查找模型池。归档中的路径必须与当前 manifest 的声明一致，必须提供
每个资源的哈希和大小；程序先校验整个归档及全部待写文件，再写入应用目录。
未声明的文件不会复制，旧归档的入口、manifest 和发布元数据不会覆盖当前源码。
匹配哈希的本地缓存无需再次下载。删除该归档会使干净环境无法构建，资源发布方应
保留固定 URL 与内容。

标准 `build.py` 与 `publish_app.py` 还会静态检查 `python.imports` 对应模块是否由
wheel 或已知固件运行时提供，并检查 scheduled NPU 应用的 RKNN artifact。
检查不执行应用代码，不能替代目标设备上的真实导入和运行验证。

### 4. 本地打包与设备端测试（Owner Key 信任机制）
设备端 AppMgr 默认采用签名验证机制。为了实现本地开发与旁加载（Sideloading），推荐使用 **Owner Key（开发者所有者密钥）** 进行本地签名与安装：

1. **生成本地开发私钥与公钥（仅需一次）**：
   ```bash
   openssl ecparam -genkey -name prime256v1 -noout -out owner_priv.pem
   openssl ec -in owner_priv.pem -pubout -out owner_pub.pem
   ```
2. **在测试设备上登记 Owner 公钥（每台设备仅需一次）**：
   ```bash
   ssh root@<设备IP> "mkdir -p /userdata/local/appmgr/keys/owners && chmod 755 /userdata/local/appmgr/keys/owners"
   scp owner_pub.pem root@<设备IP>:/userdata/local/appmgr/keys/owners/<developer_name>.pem
   ssh root@<设备IP> "chmod 644 /userdata/local/appmgr/keys/owners/<developer_name>.pem"
   ```
   > 登记完成后，设备将永久信任由该私钥签署的所有应用包。

3. **本地打包与签名**：
   ```bash
   # 1. 确定性打包
   python3 market/packaging/build.py apps/<app_id> --out dist/

   # 2. 用本地 Owner 私钥签名
   python3 market/packaging/sign.py --dist dist/ --pkg <app_id>-<version>-arm64.tar.gz --key owner_priv.pem
   ```
4. **上传安装测试**：
   - **方式一：通过 Web 后台上传（推荐）**
     浏览器登录设备后台 `http://<设备IP>/`，进入「应用中心」-> 点击「上传安装」，选择刚才生成的 `.tar.gz` 安装包及配套的 `.tar.gz.sig` 签名文件。Web 界面会自动完成上传预检（Preflight）并引导安装。
   - **方式二：通过 REST API 自动化上传并安装**
     API 采用安全的流式上传预检与显式权限确认机制：
     ```bash
     # 1. 上传包与分离签名，获取 upload_id 及预检权限声明
     UPLOAD_RESP=$(curl -s -X POST http://<设备IP>/api/app-center/v1/uploads \
       -H "Authorization: Bearer <TOKEN>" \
       -F "package=@dist/<app_id>-<version>-arm64.tar.gz" \
       -F "signature=@dist/<app_id>-<version>-arm64.tar.gz.sig")

     UPLOAD_ID=$(echo "$UPLOAD_RESP" | jq -r .upload_id)
     PERMS=$(echo "$UPLOAD_RESP" | jq .preflight.manifest.permissions)

     # 2. 显式确认权限并提交安装（如需升级/重装，可按需添加 "running_upgrade_confirmed": true 等）
     curl -s -X POST http://<设备IP>/api/app-center/v1/apps \
       -H "Authorization: Bearer <TOKEN>" \
       -H "Content-Type: application/json" \
       -d "$(jq -n \
         --arg uid "$UPLOAD_ID" \
         --argjson perms "$PERMS" \
         '{upload_id: $uid, permissions_confirmed: true, permissions: $perms}')"
     ```
   - **方式三：通过 SSH 本地 CLI 直接安装（开发调试推荐）**
     将包及签名传输至设备，直接调用设备上安装的 `appmgr` 模块：
     ```bash
     scp dist/<app_id>-<version>-arm64.tar.gz* root@<设备IP>:/tmp/
     ssh root@<设备IP> "PYTHONPATH=/usr/lib/recamera python3 -m appmgr install /tmp/<app_id>-<version>-arm64.tar.gz"
     ```
   - 安装完成后启动应用，验证功能、推理及配置项。

---

## 二、源码应用的版本检查与手动发布

### 1. 提交前检查版本

已有应用的打包内容发生变化时，请同时递增 `manifest.json` 的 `version` 和
`release.sequence`。例如，将 `0.3.0` 和序号 `6` 更新为 `0.3.1` 和 `7`。
商店按版本生成包名，设备用序号拒绝降级和同序号的不同内容。只调整内存限额、
图标或应用目录内随包分发的文档也会改变包内容。

推送到 main 或向 main 提交 PR 时，CI 按应用 ID 比较两端参与打包的 Git 文件，
忽略打包器排除的文件。提交前可以在仓库根目录检查工作区。

```bash
uv run python market/packaging/check_app_versions.py --base HEAD --worktree
```

### 2. 手动发布

1. 在 [Publish App to CDN Store](https://github.com/Seeed-Studio/recamera-pro-ext-api/actions/workflows/publish-app.yml) 选择 **Run workflow** 和包含修复的分支。推送代码只运行检查，不会自动上架。
2. 在 `app_id` 填写源码目录名，`package_url` 留空。多个应用用英文逗号分开，按输入顺序逐个发布。留空会扫描最近一次提交中变更的应用，并与线上版本比较。
3. 确认每个应用的安装包、图标和目录上传校验成功，并等到 CDN 显示新条目。批量发布逐项生效，后续失败不撤回前面已发布的更新。

### 3. 恢复目录与包不一致的应用

如果发布日志提示某个包与目录 SHA-256 不符，先恢复与原签名一致的原始文件，
或优先发布该应用的更高版本。比如客群分析的旧包损坏时，可在 `app_id` 填写
`face-analysis,inference-rv1126b`，先修复客群分析，再发布工作流推理引擎。
请勿覆盖同名版本文件或只修改目录中的哈希。

升级时仅省去将被替换的旧包。其他应用仍按原目录校验，新包仍需通过清单、
文件清单、签名和目录差异检查。新版目录还记录 `release_sequence`，发布器会拒绝
重复或回退的序号。旧目录缺少该字段时，首次升级前需核对历史发布序号。

---

## 三、外部构建应用（External Build）的打包与上架

适用于具有复杂外部构建流程的应用（例如前端经 `bun/vite` 编译、自带大量 PyPI aarch64 预编译轮子、依赖 Git Submodules 等独立组件的复杂 AI Agent 应用，如 `nanobot` 等）。

### 1. 外部打包与 Manifest 规范
外部流水线完成前端构建与轮子解析后，产物需满足标准 Manifest v2 安装包规范：
1. **包命名规范**：最终打包为 `<app_id>-<version>-arm64.tar.gz`。
2. **Manifest 依赖声明**：
   - `python.wheels[]`：若携带额外 Python 依赖，需在 `manifest.json` 中声明每个 wheel 文件名、sha256 与 size（轮子需放于 `wheels/` 目录，适配 `cp311-manylinux_2_36_aarch64` 等目标架构）；
   - `artifacts[]`：若携带模型或只读数据，在 manifest 中声明；
   - `icon.png`：应用卡片图标（≤1MB，PNG/WebP/JPG）；
   - `release.lock.json` 与 `files.sha256` (BOM)：包内完整性凭据。
   > **推荐工具**：在外部构建目录组装完毕后，直接调用官方 `python3 market/packaging/build.py <assembled_dir> --out dist/`，该工具会自动校验规范并生成标准的 BOM 与 release lock。

### 2. 双层信任模型
- **本地测试 / 个人旁加载**：使用前述 **Owner Key** 签名（`sign.py --dist dist/ --pkg <pkg> --key owner_priv.pem`），在登记过公钥的设备上直接分发运行。
- **应用商店（App Center）发布**：官方应用商店作为公开信任锚点，统一由 Seeed 官方的 **Vendor Release Key（厂商密钥）** 重新签名，并在官方 CDN 的 `catalog.json` 目录中建立全局索引。外部开发者无需持有厂商私钥。

### 3. CI 预构建包发布途径
在官方 CI 中已开通外部预构建包的直推通道：
1. 外部开发者完成打包并发布至 GitHub Releases、S3 等公网可下载地址；
2. 进入仓库 [Publish App to CDN Store 流水线](https://github.com/Seeed-Studio/recamera-pro-ext-api/actions/workflows/publish-app.yml)，点击 **Run workflow**；
3. 在 **`package_url`** 输入框中填入预构建包直链（例如 `https://github.com/<owner>/<repo>/releases/download/vX.Y.Z/<app_id>-<version>-arm64.tar.gz`）；
4. 流水线将自动拉取外部安装包，执行 Manifest 完整性与图标规范校验，由 Seeed 厂商密钥重新签名，并自动更新发布到官方应用商店 CDN。

---

## 四、开发避坑要点

1. **坐标必须归一化**：
   所有检测框、ROI 坐标必须传 `[0.0, 1.0]` 比例。如果传像素绝对值，会被系统截断为 1px 的隐形框。
2. **切勿打包平台库**：
   固件已自带 `kit` 套件及 `rknnlite`/`numpy`/`cv2` 等基础库，**切勿将 `kit/` 源码打入应用包**。
3. **图标文件要求**：
   图标必须为 PNG、WebP 或 JPEG 格式，文件大小 ≤ 1 MiB。扩展名与文件真实魔数必须一致，禁止 SVG。
4. **NPU 推理调用边界（视觉 vs 流式音频）**：
   - **视觉流水线（Frames -> Infer -> Emit）**：必须使用 Kit 的 Model Factory（`self.models.<id>.infer(...)`），由平台调度服务（`inferenced`）统一管理，严禁在应用进程内裸启 `rknnlite`，以防止与系统视频采集/VPSS 及 OSD 流水线争抢 NPU 驱动和内存。
   - **流式音频与非视觉独立负载（如 VAD / 唤醒词 / ASR 流式识别）**：若应用自管音频环形缓冲、自驱动毫秒级节奏且不使用相机帧（`needs_frames = False`, `needs_model = False`），如需直连本地 RKNN 运行时以规避 IPC 开销，必须满足以下完整契约：
     1. 在 `manifest.json` 中声明独占模式：`"resources.claims": [ {"name": "npu.rknn", "mode": "exclusive"} ]`；
     2. 运行时必须通过 `kit.resources.ExternalNpuLease`（或 `RknnSession`）向 `inference-control.sock` 取得 broker 独占租约并完成 READY 握手（确保固件内建推理已停妥并交接 NPU 所有权）；
     3. 进程退出或异常时必须安全释放 lease 租约与 RKNN 句柄（推荐使用 `kit.runtime.rknnlite.RknnLiteRuntime` 保护层管理生命周期与输出内存回收）。
