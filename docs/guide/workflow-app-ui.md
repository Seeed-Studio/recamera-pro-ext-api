# 工作流推理引擎与应用中心

[Inference RV1126B](../../apps/inference-rv1126b/README.md) 从 Roboflow 工作空间取得定义，使用设备摄像头或 RTSP 视频持续推理。工作流在 Roboflow 工作空间中编排。应用中心负责配置、启停、模型准备和结果查看。

## 首次使用

1. 在 Roboflow 工作空间中保存工作流。视频部署要求一个图像输入，节点和模型须与设备兼容。准备有 `workflow:read` 权限的私有 API Key。工作空间和工作流标识见 [Roboflow 工作流管理接口](https://docs.roboflow.com/workflows/manage/manage-workflows)。
2. 从应用中心打开「工作流推理引擎」的配置，在「工作流部署」填写 API Key 和工作空间 ID。工作空间 ID 取自 `/{workspace}/workflows/{workflow_id}` 中的 `workspace`。请使用可信网络，优先通过 HTTPS 访问设备。
3. 查询云端列表并选取工作流，或直接填写工作流 ID 或别名。查询不需要启动应用。默认使用已发布的工作流。指定版本 ID 和使用草稿只能选一项。
4. 按需填写 JSON 对象形式的输入参数，选择摄像头或填写 RTSP 地址，保存配置。已保存的 Roboflow API Key 不会回显，留空保留已有密钥，输入新值可替换。
5. 点击「启动」。设备每次启动或重启都需要通过 HTTPS 访问 `api.roboflow.com`。收到第一帧推理结果后应用显示为运行中，随后可查看结果。关闭结果窗口只停止浏览器轮询。

## 启动和失败处理

- AppMgr 检查有效配置，缺少必填项时阻止启动。保存配置时只校验格式，云端列表查询或启动时才会验证访问权限。修改正在运行的应用的重启类配置，会保存新配置并重启。
- AppMgr 在分配设备资源和启动进程前下载定义，检查结构、图像输入、大小和步数限制。下载失败会停止本次启动，不能用上次文件代替。停止、卸载或更换配置后，原下载请求不能覆盖下一次启动的快照。
- 每次部署使用固定快照 `rf_cloud_active`。快照由 AppMgr 原子写入 `APPDATA_DIR/inference-rv1126b/workflows/{sha256(id)}.json`。同一次启动在等待模型和资源期间复用该快照。单文件上限 256 KiB，目录最多 32 个工作流、合计 768 KiB。旧编辑器文件会保留，不参与自动模型准备。
- 模型权重与定义分开管理。设备检查本次工作流引用的模型，缺少的模型会进入「工作流模型」任务。部分模型需要借助 SenseCraft 转换，可能涉及模型上传，请先确认使用权限。需要登录时任务等待授权，获得授权后继续。模型不兼容或任务失败时请在模型管理中查看原因。
- 模型和设备资源可用后，AppMgr 才会启动应用。引擎加载、视频源或首帧推理失败时不会报告就绪。运行期间的故障遵循应用原有的重启策略。

## 版本和接口

完整功能需要配套的 App Center Web 前端、包含 `workflow_start.py` 和 `workflow_download.py` 的 AppMgr 固件，以及应用 0.3.13 或更高版本。旧版卡片属于固件 Web 前端，单独升级应用包不会更新按钮。应用保留 `x-workflow-ui` v1 声明，0.3.13 关闭了内置编辑、画布授权和工作流写入入口。旧版 0.3.12 的配置界面由新版管理器补充云端字段，需升级应用才能关闭引擎自带的旧入口。

缺少新版 AppMgr 的设备上，0.3.13 会在应用进程中先下载工作流，再启动推理服务。这类设备没有新版管理器的启动前模型准备和停机列表查询。升级时保留现有配置中的访问口令和 API Key，原本只运行编辑服务的用户需补齐部署配置。

以下设备接口由 nginx 的 JWT 认证保护。

| 路径 | 用途 |
| --- | --- |
| GET `/api/app-center/v1/apps` | 返回 `workflow_configured` 和 `workflow_config_error`，同时区分启动、等待和运行状态 |
| GET / PUT `/api/app-center/v1/apps/{id}/config` | 读取配置及 `workflow_ui.configured`、`workflow_ui.api_key_saved`，或提交 `values` 中的变更字段 |
| POST `/api/app-center/v1/apps/{id}/workflows/cloud-list` | 提交 `workspace` 和可选的 `api_key`。本次查询的密钥不会被保存 |
| GET `/api/app-center/v1/apps/{id}/workflows` | 列出设备上已有的工作流名称和 ID |
| GET `/api/app-center/v1/apps/{id}/workflows/runtime` | 读取部署和视频状态，支持 `include_result=true` 与 `include_overlay=true` |
| GET `/api/app-center/v1/apps/{id}/workflows/preview` | 按 `pipeline_id` 和 `output` 查询预览图像 |

启动请求返回 HTTP 202 时仅表示请求已进入队列。操作记录为 `completed` 且结果为 `pending=true`、`started=false` 时，设备仍在等待模型或资源。此时可以停止应用，也可以继续查看应用列表中的运行状态。操作记录为 `succeeded` 且 `started=true` 时，应用已就绪。

结果接口使用设备的本地访问口令访问固定的回环地址。管理器在读取前后核对实例和代次，防止拼接重启前后的结果。Roboflow API Key 与本地推理服务访问口令应分别设置。

## 测试

`market/appmgr/tests/test_workflow_*.py` 覆盖配置、云端查询与下载、启动顺序、失败处理、模型准备和结果读取。`apps/inference-rv1126b/tests` 覆盖应用包、关闭画布入口和首帧就绪。这些测试使用模拟云服务，无需提供私人密钥。
