# Inference Workflows for RV1126B

应用中心的 Workflow 应用源码。应用入口、配置、图标、应用打包和生命周期测试在本目录维护。
Roboflow Workflow 引擎、RKNN/相机适配和轻量依赖构建工具在
[mjq2020/inference 的 rv1126b 分支](https://github.com/mjq2020/inference/tree/rv1126b)维护。
`engine-source.lock.json` 固定引擎提交；构建不跟随分支最新版本。

## 配置与运行

在 Roboflow 工作空间中编辑工作流，使用一个图像输入和设备支持的节点、模型。
在应用中心打开「应用配置 → 工作流部署」，填写前三项必填配置。可从 Roboflow
API 路径 `/{workspace}/workflows/{workflow_id}` 确认两个 ID，无需粘贴完整地址。

| 配置 | 用途 |
| --- | --- |
| Roboflow API Key | 有权读取工作空间的私有 API Key。与设备的本地访问口令分开设置。 |
| 工作空间 ID | 路径中的 `workspace`。 |
| 工作流 ID | 路径中的 `workflow_id`。 |
| 已发布版本 ID | 默认留空，使用最新发布版。可填入指定版本 ID。 |
| 使用草稿 | 默认关闭。开启时下载当前草稿，需要将版本 ID 留空。 |

按需配置 JSON 输入参数、摄像头或 RTSP 视频源及处理帧率，保存后启动或重启。
每次启动都需要联网下载指定定义。下载或校验失败时应用停止，不会改用上一次的文件。
模型须已能在本地运行，下载工作流不会把任意云端模型转换成 RKNN。
工作流成功处理第一帧后，应用才会上报就绪，可在应用卡片中查看推理结果。

支持启动下载的 AppMgr 会在启动进程前准备快照，并将内部 `workflow_id` 设置为
`rf_cloud_active`。应用校验并读取这一快照，不再发起第二次下载。旧固件缺少
`appmgr.workflow_download` 时，应用通过 HTTPS 直接从 `api.roboflow.com`
获取定义，校验后使用引擎的原子存储写入同一快照。旧版界面可能仍显示编辑入口，
需要升级 Web 和固件才能移除这些控件。该版本应用不再提供本地或嵌入式编辑器。

## 标准构建与发布

本应用直接使用项目统一的 `fetch_assets.py → build.py → publish_app.py` 流程，
CI 不需要识别应用名称、调用专用构建脚本或另行检出引擎仓库。
在仓库根目录执行：

```sh
uv run --frozen python market/packaging/fetch_assets.py apps/inference-rv1126b
uv run --frozen python market/packaging/build.py apps/inference-rv1126b --out dist/workflow
```

输出 `dist/workflow/inference-rv1126b-0.3.13-arm64.tar.gz`。可以在不签名、不上传的
情况下验证最终包：

```sh
uv run --frozen python - <<'PYTHON'
import sys
sys.path.insert(0, "market/packaging")
from publish_app import inspect_package
info = inspect_package("dist/workflow/inference-rv1126b-0.3.13-arm64.tar.gz")
print(info["id"], info["version"], info["members"])
PYTHON
```

`manifest.json` 是完整的发布声明，不再是依赖列表为空的构建模板。它固定了 64 个
ARM64/Python 3.11 兼容 wheel、默认 RKNN 模型、模型元数据和引擎来源记录，包含每个
文件的 SHA-256 与大小。`python.imports` 保留 `inference_edge_probe`；标准构建及发布
检查会确认该模块确实在 wheel 中，scheduled NPU 模型也必须以 RKNN artifact 声明。
设备安装时仍会执行实际导入检查。

资源由通用下载器读取 `x-asset-bundle` 获取。目前使用已发布的完整 `0.3.9` 包作为
固定资产归档，归档本身也按 SHA-256 和大小校验。下载器只取当前 manifest 明确声明的
资源，不复制旧包的应用入口、manifest、BOM 或 release lock；本次入口和配置始终来自
当前源码。模型和 wheel 不提交到 Git，也不依赖开发机已有文件。
**该历史归档仍是构建输入，必须保留在 CDN。** 后续可以改成独立资产归档，只需同步
更新资源及归档的 URL、哈希和大小；不得让固定 URL 指向不同内容。

完整包包含 `manifest.json`、`release.lock.json`、`files.sha256`、`engine-source.json`、
应用私有 wheels 和模型；测试与开发构建脚本由 `package.exclude` 排除。
NumPy、OpenCV、Kit、RKNN 和调度服务仍由固件提供。引擎 wheel 版本保持 `0.3.8`，
对应 `engine-source.lock.json` 固定的提交；应用版本与引擎 wheel 版本独立。

GitHub Actions 发布时选择 `app_id=inference-rv1126b`，执行与其他应用相同的标准流程。
签名和上架仍使用项目原有发布步骤。应用版本 `0.3.13` 的 `release.sequence` 为 `18`。
更新已发布的应用时，请同时递增版本号和发布序号。

## 更新引擎资产

`build.py` / `build_app.py` 保留用于维护者从固定引擎提交重新构建、审核 wheel 和模型，
不是标准 CI 的入口。需要更新引擎时，先准备兼容的 RKNN 模型目录
`<model-root>/<model-id>/<version>/model.json`，再运行：

```sh
uv run --python 3.11 apps/inference-rv1126b/build.py \
  --model-root /path/to/model-store \
  --out dist/workflow-assets
```

该维护路径会获取锁定提交、准备离线依赖、检查依赖闭包和模型契约。审核并发布资产后，
把新的 `python.wheels`、`artifacts`、`models` 以及固定资产归档信息更新回 manifest，
同时更新引擎来源锁文件。最后必须从干净目录重新运行上面的标准构建命令，
不能只以维护脚本的成功作为标准 CI 可用的证明。

## 默认访问与升级

- 新安装默认监听 `0.0.0.0:9001`。仅在应用中心查看结果时可选择「仅设备本机」。
- 启用局域网访问且口令为空时，应用自动生成并保存随机口令。可在「应用配置 →
  服务访问 → 访问口令」查看或修改。受保护的本地 API 继续使用此口令。
- `/device` 仍可跳转到应用中心结果页。画布、编辑会话和工作流写入接口已关闭。
- 升级保留原有工作流文件、模型绑定、访问口令和监听配置。请补齐上述云端配置，
  原先选择的本地草稿不再作为自动启动来源。
- 引擎自己的命令行服务仍默认仅本机访问；这里的默认值只针对受应用中心管理的应用。

## 开发与测试

修改应用入口/配置时改本目录；修改执行引擎时先提交到引擎仓库，再更新锁文件的完整提交号。
应用版本与引擎 wheel 版本独立，纯应用配置修改无需给引擎重复发版。

标准打包回归不需要引擎仓库，会在普通 CI 和发布前运行：

```sh
uv run --frozen pytest market/packaging/ apps/test_manifest_schema.py
```

运行时集成测试另需已准备好引擎测试依赖的 Python 3.11 虚拟环境：

```sh
INFERENCE_ENGINE_ROOT=/path/to/inference \
INFERENCE_RUNTIME_PROFILE=rv1126b \
PYTHONPATH=/path/to/inference:$PWD \
uv run --active --no-project pytest apps/inference-rv1126b/tests
```

测试覆盖启动配置、旧固件下载、快照校验、编辑入口关闭、LAN 认证、口令持久化、
Kit 首帧就绪与退出、端口冲突、应用资源及固定源码导出。离线测试使用模拟相机，
仍需在目标固件上验证相机和 NPU。
