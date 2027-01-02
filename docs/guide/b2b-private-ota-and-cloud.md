# B2B 私有 OTA 与自有云接入指南

> 适用设备：reCamera Pro（RV1126B / `recamera_v2`）。
> 面向对象：需要对接自有云平台、私服分发应用/模型/固件并保持断网可靠性的方案商与 B2B 开发者。
> 事实来源：本仓 `market/appmgr/`（`store_download.py`、`trust.py`、`uploads.py`、`installer.py`、`operations.py`、`server.py`、`paths.py`、`manifest.py`）、`kit/config.py`、`kit/adapters/output_sink.py`、`apps/cvsprout-link/`；系统固件 OTA 边界核对自 v1.3.9 独立固件仓（`recamera_web_backend` commit `7b21dd65`、`recamera_ipc` commit `284ab84`、`BoardConfig_Recamera2` commit `7920970` 及 `project` Recovery 脚本）。

---

## 1. 架构边界总览

reCamera Pro 出厂侧服务均面向**局域网被动调用**或**固定官方商店源**。B2B 方案商落地自有云与私有 OTA 时，应遵循以下四条明确边界：

| 场景 | 本机控制面入口 | 信任与校验机制 | 回滚边界 | 数据持久化 |
|---|---|---|---|---|
| **应用私有 OTA** | `http://127.0.0.1:8130/api/app-center/v1/{uploads,apps,operations}` | Owner P-256 ECDSA 公钥（`/userdata/local/appmgr/keys/owners/`） | 禁止降级安装；车队回退走**正向递增 `release.sequence`** | `/userdata/local/appdata/<app_id>/` 升级保留 |
| **纯模型 OTA**（内建推理） | `http(s)://127.0.0.1/cgi-bin/entry.cgi/model/{upload,info,inference,inference-restart}` | `md5sum` 校验（客户端须先自行完成云端哈希/签名核验） | 验证超时且满足条件时尝试恢复原 `sModel`（参考 `cvsprout-link`） | 写入设备模型目录 |
| **系统固件 OTA**（`internal` 接口） | `https://127.0.0.1/cgi-bin/entry.cgi/system/firmware-upgrade?upload-type=resumable` + `/system/recovery` | 固件本身**无密码学签名校验**；必须由设备端 Agent 下载后先行验签 | 单槽位 + Recovery 续刷设计，**无 A/B 启动失败自动回滚**（断电恢复边界需真机验证） | `/userdata` 跨固件 OTA 保留，`rootfs`/`/oem` 整分区覆盖 |
| **跨公网自有云连接** | 扩展 App 内嵌出站 Agent（`permissions.network.outbound`） | 客户云端 TLS + 单设备凭证（Token / mTLS） | 应用进程崩溃由 `appmgr` 按 `health.restart` 策略拉起 | 必须写入 `appdata_root()`，禁止写入 `rootfs` 或安装目录 |

---

## 2. 应用私有 OTA 标准链路

### 2.1 官方商店源锁定约束

`market/appmgr/store_download.py` 将官方应用商店目录硬编码锁定在 Seeed 官方 CDN：

```
https://sensecraft-statics.seeed.cc/solution-app/recamera_pro/catalog.json
```

下载器校验安装包 URL 必须匹配同一 `STORE_ROOT` 前缀且禁止 HTTP 重定向。因此 **`appmgr` 不支持将应用商店源直接指向客户自建的 `catalog.json`**。B2B 私有分发应采用 **Owner Key 信任 + 设备端 Agent 调用本机 `127.0.0.1:8130` 上传安装 API** 的标准链路。

### 2.2 Owner ECDSA 公钥信任管理

`appmgr` 支持在固件内置不可变 Vendor 信任锚之外，通过 **Owner Trust Store** 追加客户自持的 **P-256 ECDSA** 公钥（默认上限 `MAX_OWNER_KEYS=16`，单公钥文件上限 64 KiB，持久化目录 `/userdata/local/appmgr/keys/owners/`，跨应用和固件 OTA 保留）：

| 方法与路径 | 说明 |
|---|---|
| `GET /api/app-center/v1/trust` | 列出当前所有信任锚（不可变 Vendor 公钥 + 已登记的 Owner 公钥）及配额上限 |
| `POST /api/app-center/v1/trust/owners` | 登记一把 Owner 公钥；JSON 请求体须含 `confirm_trust: true`、`label`（`[A-Za-z0-9][A-Za-z0-9_.-]{0,47}`）与 `public_key`（PEM 字符串）；新登记返回 `201`，已存在返回 `200` |
| `DELETE /api/app-center/v1/trust/owners/<sha256_hex_64>` | 按 64 位小写/大写十六进制 SHA-256 指纹移除指定 Owner 公钥（不含 `sha256:` 前缀） |

示例：经本机 `127.0.0.1:8130` 登记客户 Owner 公钥（出厂预置或初始化脚本执行一次即可；如设备未预装 `jq`，建议在 Python Agent 中用标准库 `json` + `urllib` 直接构造请求）：

```sh
PUB_PEM=$(cat owner_pub.pem)
curl -fsS -X POST http://127.0.0.1:8130/api/app-center/v1/trust/owners \
  -H "Content-Type: application/json" \
  -d "$(jq -n --arg label "acme-fleet-prod" --arg key "$PUB_PEM" \
        '{confirm_trust: true, label: $label, public_key: $key}')"
```

也可在产线预置阶段直接将 PEM 公钥写入 `/userdata/local/appmgr/keys/owners/<label>.pem`（密钥生成、打包与离线签名命令见 [app-publishing-and-permissions-guide.md](./app-publishing-and-permissions-guide.md) §4）。

> **安全边界**：经本机 `127.0.0.1:8130` 直接调用 `/api/app-center/v1/uploads`（非浏览器经 nginx JWT 认证的同源 Web 路由）时，`appmgr` 将其标记为 `source: "api-client"`、`channel: "app-center-v1-direct"` 并**强制要求通过可信签名校验**，任何未签名包都会在预检阶段被拒绝。

### 2.3 端到端静默升级流程

> **前置契约**：`POST /api/app-center/v1/apps` **仅接受 Manifest v2（`manifest_version == 2`）且静态预检全部通过**的安装包；上传返回 HTTP `201` 仅表示暂存和预检对象已生成，客户端必须在提交安装前核对 `preflight.manifest_version` 与 `preflight.checks[].passed`。

完整私有 OTA 闭环分为 5 步：

1. **云端确定性打包与私钥签名**：在客户 CI 中用 `market/packaging/build.py` 生成 `<app_id>-<version>-arm64.tar.gz`，再用客户离线/KMS 保管的 P-256 Owner 私钥经 `market/packaging/sign.py` 生成配套分离签名 `<app_id>-<version>-arm64.tar.gz.sig`，上传至客户私有 HTTPS/OSS 托管服务。
2. **设备端 Agent 拉包并核验完整性**：设备端 Agent 收到云端升级任务后，通过校验服务器证书的 HTTPS 下载 `.tar.gz` 与 `.tar.gz.sig` 至 `/tmp`（或 `appdata_root()` 下的临时子目录），先在本地核对包 SHA-256。
3. **流式上传与预检核查（`POST /api/app-center/v1/uploads`）**：
   - 使用 `multipart/form-data`，字段名固定为 `package` 与 `signature`；
   - `signature` 的上传文件名**必须严格等于 `package` 文件名加 `.sig`**（上限 16 KiB），否则被 `uploads.py` 拒绝；
   - 返回 HTTP `201` 后，客户端必须检查 `preflight.manifest_version == 2` 且 `preflight.checks` 中每一项的 `passed == true`（例如 `manifest-v2`、`resources`、`signature` 等）；任一检查未通过时，调用 `DELETE http://127.0.0.1:8130/api/app-center/v1/uploads/<upload_id>` 清理暂存并上报失败，不再继续提交安装。
4. **提交静默安装/升级（`POST /api/app-center/v1/apps`）**：
   - JSON 请求体必须传入 `upload_id`、`permissions_confirmed: true` 以及与 `preflight.manifest.permissions` **逐字段完全一致**的 `permissions`；
   - 检查 `preflight.install_context.confirmation_required`：若包含 `running_upgrade_confirmed`（目标应用正在运行，升级需先停后启）或 `force_reinstall_confirmed`（重装相同 `release_id`），在请求体中对应置 `true`；
   - 成功受理返回 HTTP `202` 与 `{"operation": {"id": "...", "status": "queued", ...}}`（相同 `upload_id` 与相同确认参数的重试在操作记录仍保留于历史窗口内时为幂等重放）。
5. **带超时轮询操作终态（`GET /api/app-center/v1/operations`）**：
   - 定期拉取操作列表并按 `operation.id` 匹配，直至 `status` 进入 `succeeded` 或 `failed`；
   - 必须设置总截止时间并以剩余时间限制单次 HTTP 请求超时（如 `curl --max-time`），同时处理记录缺失分支（`market/appmgr/operations.py` 历史记录上限 200 条，极端高频操作下旧记录可能被淘汰导致查询返回空）。若轮询超时，应归为**结果待核实**，先查当前已装版本与操作状态，勿直接重复提交升级。

> **独立 Agent 升级其他 App vs Agent 自升级**：
> - 当由独立的常驻管理 App 升级**其他**业务 App 时，管理进程不会中断，可直接按下方流程轮询至终态。
> - 当出站 Agent 内嵌在**待升级的目标 App 自身**时，`appmgr` 在目录替换前会停止该应用进程组并在安装完成后重启新版本（见 `market/appmgr/server.py` 与 `supervisor.py`），旧进程会在升级途中退出并丢失内存中的 `OP_ID` 与轮询状态。此类自升级场景下，必须在调用 `POST /api/app-center/v1/apps` **之前**将任务标识、`target_version`、`upload_id` 及确认参数持久化落盘到 `appdata_root()`（含目录 `fsync`），由重启后的新进程读取落盘任务，再结合 `GET /api/app-center/v1/operations` 与 `GET /api/app-center/v1/apps` 核对实际终态并向云端回报；若提交请求本身因进程终止未收到响应，可基于 `upload_id` + 相同请求参数的幂等重放机制安全对账。

以下 shell 示例展示完整请求协议（示例使用 `bash` + `curl` + `jq` 且以系统墙上时间 `date +%s` 计超时，仅假定系统时钟稳定；实际设备端 Agent 建议直接使用 Python 标准库 `urllib` / `http.client` + `json`，并用 `time.monotonic()` 计算截止时间以避免 NTP 校时回拨拉长等待，同时不依赖目标镜像预装 `jq`）：

```bash
set -euo pipefail
PKG="/tmp/my-app-1.2.0-arm64.tar.gz"
SIG="${PKG}.sig"
APPMGR="http://127.0.0.1:8130"
TIMEOUT_SEC=300

# 1. 上传安装包与分离签名并获取预检结果
UPLOAD_RESP=$(curl -fsS -X POST "${APPMGR}/api/app-center/v1/uploads" \
  -F "package=@${PKG}" \
  -F "signature=@${SIG}")

UPLOAD_ID=$(echo "$UPLOAD_RESP" | jq -r '.upload_id')

# 2. 校验 Manifest v2 与所有静态预检项，不通过则立即清理暂存
PREFLIGHT_OK=$(echo "$UPLOAD_RESP" | jq '
  (.preflight.manifest_version == 2)
  and ((.preflight.checks // []) | length > 0 and all(.passed == true))
')
if [ "$PREFLIGHT_OK" != "true" ]; then
  echo "preflight failed:" >&2
  echo "$UPLOAD_RESP" | jq '.preflight.checks' >&2
  curl -fsS -X DELETE "${APPMGR}/api/app-center/v1/uploads/${UPLOAD_ID}" >/dev/null || true
  exit 1
fi

PERMS=$(echo "$UPLOAD_RESP" | jq '.preflight.manifest.permissions')
NEED_RUNNING=$(echo "$UPLOAD_RESP" | jq '(.preflight.install_context.confirmation_required // []) | index("running_upgrade_confirmed") != null')
NEED_REINSTALL=$(echo "$UPLOAD_RESP" | jq '(.preflight.install_context.confirmation_required // []) | index("force_reinstall_confirmed") != null')

# 3. 提交静默安装/升级
BODY=$(jq -n \
  --arg uid "$UPLOAD_ID" \
  --argjson perms "$PERMS" \
  --argjson run_ok "$NEED_RUNNING" \
  --argjson reinstall_ok "$NEED_REINSTALL" \
  '{upload_id: $uid, permissions_confirmed: true, permissions: $perms}
   + (if $run_ok then {running_upgrade_confirmed: true} else {} end)
   + (if $reinstall_ok then {force_reinstall_confirmed: true} else {} end)')

OP_RESP=$(curl -fsS -X POST "${APPMGR}/api/app-center/v1/apps" \
  -H "Content-Type: application/json" \
  -d "$BODY")
OP_ID=$(echo "$OP_RESP" | jq -r '.operation.id')

# 4. 带总截止时间与单次请求超时限制轮询 /operations 至终态（适用于外部/独立管理进程）
DEADLINE=$(( $(date +%s) + TIMEOUT_SEC ))
while true; do
  NOW=$(date +%s)
  REMAINING=$(( DEADLINE - NOW ))
  if [ "$REMAINING" -le 0 ]; then
    echo "operation ${OP_ID} timed out after ${TIMEOUT_SEC}s; verify installed state before retrying" >&2
    exit 1
  fi
  REQ_TIMEOUT=$(( REMAINING < 10 ? REMAINING : 10 ))
  if ! RESP=$(curl -fsS --max-time "$REQ_TIMEOUT" "${APPMGR}/api/app-center/v1/operations"); then
    echo "operation ${OP_ID} poll failed or timed out; verify installed state before retrying" >&2
    exit 1
  fi
  if [ "$(date +%s)" -ge "$DEADLINE" ]; then
    echo "operation ${OP_ID} exceeded deadline (${TIMEOUT_SEC}s); verify installed state before retrying" >&2
    exit 1
  fi
  STATUS=$(echo "$RESP" \
    | jq -r --arg id "$OP_ID" '(.operations // []) | map(select(.id == $id)) | .[0].status // ""')
  echo "operation ${OP_ID}: ${STATUS:-missing}"
  case "$STATUS" in
    succeeded) exit 0 ;;
    failed)    exit 1 ;;
    "")
      echo "operation ${OP_ID} not found in history; verify installed state" >&2
      exit 1
      ;;
  esac
  REMAINING=$(( DEADLINE - $(date +%s) ))
  if [ "$REMAINING" -le 0 ]; then
    echo "operation ${OP_ID} timed out after ${TIMEOUT_SEC}s; verify installed state before retrying" >&2
    exit 1
  fi
  sleep $(( REMAINING < 2 ? REMAINING : 2 ))
done
```

> **鉴权与同源说明**：`market/appmgr/server.py`（`_require_safe_mutation_origin`）对变更请求的规则为：若请求带 `Origin` 头，必须严格匹配同源；仅在**不带 `Origin` 头**时，才允许直连 loopback `Host`（如 `127.0.0.1:8130`）或显式 `Authorization: Bearer <token>` 放行。外部经 nginx 反代访问仍须满足 JWT 认证边界。

---

## 3. 版本防降级与正向回滚规范

### 3.1 防降级硬约束（`installer.py`）

`market/appmgr/installer.py` 的 `_check_release_progression()` 在安装包替换前执行严格的序号单调校验：

- **拒绝降级**：当 `new_manifest.release.sequence < installed_manifest.release.sequence` 时，直接报错 `release downgrade refused` 并中止安装；
- **拒绝同序号不同内容**：当 `new_sequence == installed_sequence` 但 `release_id` 不同时，同样拒绝安装，防止同序号被替换为不同载荷。

### 3.2 本地回滚能力与正向回滚规范

- **事务内自动尝试回滚**：升级解包、目录切换或健康启动失败时，`appmgr` 会自动尝试回滚至原版本；但若旧版本恢复启动也失败或发生文件系统错误，`appmgr` 会保留未完成的恢复事务并标记 `teardown_pending`（见 `market/appmgr/server.py`），**不会静默保证旧版本已恢复运行**。车队管理端收到安装失败后，应查询已装版本、运行态与健康状态确认实际落点，再决定后续处置。
- **单代本地 `.prev` 回滚**：升级成功后若设备仍保留上一代 `.prev` 副本及对应虚拟环境回滚记录，可调用 `POST http://127.0.0.1:8130/api/app-center/v1/apps/<app_id>/rollback`（返回 `202` + `operation`）恢复到上一代。注意文件恢复与服务重启分离：即使该操作最终记为 `succeeded`，若旧版本重启失败，返回结果仍可能包含 `restarted: false` 与 `restart_error`（见 `market/appmgr/server.py`），客户端必须同时核对 `result.was_running`、`result.restarted`、`result.restart_error` 与应用当前健康状态。该机制仅限本机紧邻上一代，无法跨多代或对新装设备统一下发。
- **车队级标准回退方式——正向回滚**：若已发布版本在线上暴露问题、需要批量回退至旧版代码，**禁止直接重发旧版包**；正确做法是：
  1. 在代码仓切出或还原已知稳定版本的源码；
  2. 在 `manifest.json` 中**递增 `release.sequence`**（严格大于线上坏版本的序号），并同步递增语义化版本 `version`（例如从 `1.2.0` 递增至 `1.2.1`；注意设备端 `installer.py` 校验 `release.sequence` 单调递增，而商店发布工具 `market/packaging/publish_app.py` 还会校验 SemVer 版本核不重复/不回退，因此勿使用 `1.2.0-revert1` 这类预发布后缀）；
  3. 重新执行确定性打包与 Owner 私钥签名，作为标准正向升级包推送至车队。

---

## 4. 纯模型 OTA 路径（固件内建推理场景）

如果业务不部署自定义推理 App，仅需定期更新固件内建推理所用的 `.rknn` 模型，可直接通过本机 `entry.cgi` 控制面完成热更新（本机 `127.0.0.1` 免 JWT；注意两种 HTTP/HTTPS 重定向实现差异：通用客户端如 `kit/adapters/cgi_control.py` 支持 80↔443 双向单跳跟随，见 [control-api.md](./control-api.md) §1.3，而下文参考实现 `SystemModelClient` 默认从 `http://127.0.0.1:80` 起跳，仅接受单跳指向已校验回环地址的 HTTPS 重定向，拒绝重定向回 HTTP）：

1. **分片上传模型**：
   - 初始化：`POST /cgi-bin/entry.cgi/model/upload?upload-type=resumable`（`Content-Type: text/plain`，空 body），取回会话 `id`；
   - 分片写入：`POST /cgi-bin/entry.cgi/model/upload?id=<session>`（`Content-Type: text/plain`，固件返回 HTTP `308` 与 `{"range": "bytes 0-<end>"}` 表示已接收偏移，**308 无 `Location` 头，不是 HTTP 重定向**）；
   - 校验落盘：`POST /cgi-bin/entry.cgi/model/upload?start=<session>&File-name=<name>.rknn&md5sum=<md5>`。
2. **写入模型元数据**：`POST /cgi-bin/entry.cgi/model/info?File-name=<name>.rknn`（JSON 写入类别表、算法类型、md5sum、size 等）。
3. **切换并生效**：调用 `POST /cgi-bin/entry.cgi/model/inference?id=0` 激活新模型（`{"iEnable": 1, "sModel": "<name>.rknn", "iFPS": <n>}`），按需调用 `POST /cgi-bin/entry.cgi/model/inference-restart?id=0` 重启内建推理。

仓库内提供完整参考实现：**[`apps/cvsprout-link/system_models.py`](../../apps/cvsprout-link/system_models.py)**，包含：
- `SystemModelClient`（默认入口 `http://127.0.0.1:80`，仅接受单跳指向已校验回环地址的 HTTPS 重定向并 pin 本地设备证书，含分片断点核对）；
- `Journal`（使用预写日志、临时文件 `fsync`、原子替换及日志目录 `fsync`，用于在进程中断或通信异常后核对操作状态，降低重复写入风险；首次创建日志目录时未对父目录执行 `fsync`，断电恢复边界仍需核实）；
- 激活后 30 秒内轮询核对 `sStatus == "running"` 且 `iActualFPS > 0`；验证超时且配置未被并发修改、无 `bExternalHold` 且元数据仍匹配时进入 `rolling_back` 尝试恢复旧模型，恢复失败时上报 `error_code=rollback_failed`（`status=unknown`）。进程中断后按日志阶段对账：**仅当持久化阶段为 `rolling_back` 且旧模型满足恢复条件时**才确认回滚并上报 `status=failed` / `error_code=activation_failed` / `rollback_status=restored`；在 `activating` 或 `verifying` 阶段中断且无法确认目标模型已就绪时，即使当前仍为旧模型，在未命中更具体错误（如元数据不一致时上报 `artifact_integrity_failed`）的情况下也上报 `status=unknown` / `error_code=deployment_interrupted` 交由云端处置。

---

## 5. 系统固件 OTA 边界与私有升级建议

> **稳定性提示**：[control-api.md](./control-api.md) §2.1 将 `/system/firmware-*` 与 `/system/recovery` 标注为 **`internal`（不承诺冻结）**。以下行为核对自 v1.3.9 独立固件仓（`recamera_web_backend` `src/system_api.cpp` commit `7b21dd65`、`recamera_ipc` `common/system/system.c` commit `284ab84`、`BoardConfig_Recamera2` commit `7920970` 及 `project/scripts/RkLunch-recovery.sh` / `RK_OTA_update_helpers.sh`）；跨固件大版本升级前须在目标固件上核验接口字段与行为。

### 5.1 固件现有实现边界（必须提前评估）

1. **`upload-type=network` 不支持自定义私有服务器**：
   - `POST /cgi-bin/entry.cgi/system/firmware-upgrade?upload-type=network` 的 `sReleaseURL` 在 v1.3.9 `system_api.cpp` 中硬编码仅解析 `github.com/<owner>/<repo>`（转换为 `https://api.github.com/repos/<owner>/<repo>/releases/latest`），传入自有 HTTP/OSS 链接会直接返回 `400`；
   - 且该网络下载路径在 curl 中禁用了 TLS 证书校验（`CURLOPT_SSL_VERIFYPEER=0`），不满足 B2B 私有 OTA 的传输安全要求。
2. **系统固件升级无密码学签名校验**：
   - `network` 模式仅比对同一 GitHub API 响应提供的 SHA-256；
   - `resumable` 模式仅校验请求附带的 `md5sum` 及 tar 内是否包含 `boot.img`、`rootfs.img`、`RK_OTA_update.sh`；
   - Recovery 阶段的预检仅检查 `RK_OTA_update.sh` 语法及各镜像不超分区大小。**固件本身不校核发布方数字签名**。
3. **单槽位 Recovery 续刷设计，无 A/B 启动失败自动回滚**：
   - 设备存储布局为单槽位 + 独立 Recovery（`env` / `idblock` / `uboot` / `misc` / `recovery` / `boot` / `rootfs` / `userdata`）；
   - `POST /cgi-bin/entry.cgi/system/recovery` 重启进入 Recovery 后，脚本先向 `misc` 分区写入 `boot-recovery` 标志，再以 `dd` 原地覆盖 `uboot`/`boot`/`rootfs`，写完 `sync` 后清除标志；
   - 该机制在设计上用于在刷写中途断电后于下次上电重进 Recovery 续刷，但**不能替代 A/B 冗余**（尤其涉及 `uboot` 原地覆写等窗口仍存在硬件级风险，真实断电续刷边界**须在目标固件与硬件上真机验证**）；且**若新固件 `boot.img` / `rootfs.img` 本身存在缺陷导致无法启动，没有 A/B 双槽自动回退旧系统的机制**。

### 5.2 私有固件 OTA 推荐实施路径

B2B 车队不应依赖 `upload-type=network`，应采用「**设备端 Agent 安全拉取验签 + 本机 `resumable` 导入**」：

1. **云端签名托管**：客户私有 OTA 服务器托管固件包及独立的密码学签名（例如 Ed25519 / ECDSA-SHA256）。
2. **Agent 下载并验签**：设备端 Agent 通过严格校验 TLS 证书的 HTTPS 拉取固件包与签名，使用预置公钥校验签名和 SHA-256；验签不通过立即丢弃，不触碰固件升级接口。
3. **本机分片上传**：通过 `127.0.0.1` 走 `POST /cgi-bin/entry.cgi/system/firmware-upgrade?upload-type=resumable`（初始化获取上传会话标识 → 分片上传 → 携带 `start=<id>&md5sum=<md5>` 完成提交；具体响应字段以目标固件实测为准），可查询 `GET /cgi-bin/entry.cgi/system/update-status` 核对状态。
4. **受控触发 Recovery**：确认设备处于允许维护窗口后，调用 `POST /cgi-bin/entry.cgi/system/recovery` 进入 Recovery 刷写。
5. **量产发版纪律**：严格执行小批量灰度放量、尽量避免无必要修改 `uboot.img`，并在全量推送前对目标固件完成真机断电续刷与升级后冷启动回归验证。

---

## 6. 自有云连接与数据持久化规范

### 6.1 跨公网连接模式（出站 Agent）

设备的 `entry.cgi`、`appmgr`（`127.0.0.1:8130`）与 `go2rtc`（`127.0.0.1:1984`）均是局域网被动服务，无法在家庭或企业 NAT 后被公网后台直连，且 `appmgr` 经 nginx 强制校验同源/凭证规则。

标准 B2B 接入架构为**在扩展 App 中内嵌轻量出站 Agent**：
- **权限声明**：在 `manifest.json` 的 `permissions` 中必须同时声明 `sdk`、`filesystem` 与 `network` 三个必填字段（`market/appmgr/manifest.py` 强制校验）；将出站目标填入 `permissions.network.outbound`，将持久化写入填入 `permissions.filesystem.write`（参考 [`apps/cvsprout-link/manifest.json`](../../apps/cvsprout-link/manifest.json)）：
  ```json
  "permissions": {
    "sdk": [],
    "filesystem": {
      "read": ["app", "appdata", "artifacts"],
      "write": ["appdata", "tmp"]
    },
    "network": {
      "listen": [],
      "outbound": ["configured.server_url", "device.control"]
    }
  }
  ```
  > 若 Agent 同时调用帧代理或结果回注，按需在 `"sdk"` 中填入对应枚举（如 `["frame.read", "result.publish"]`）。
- **上下行链路**：Agent 通过加密长连接（WSS / MQTT over TLS）或轮询（HTTPS）主动连接客户云端，上报设备心跳、状态与事件，接收远程抓拍、配置变更、应用/模型/固件 OTA 指令，并在本地经 `127.0.0.1` 调用 `entry.cgi` 与 `appmgr`。
- **用户与多租户边界**：设备本地仅有单 `admin` 管理员账号的 JWT 认证；终端用户、家庭成员、机构组织架构及权限分享应全部建设在客户云端，设备侧只保存单设备唯一凭证（设备 Token 或 mTLS 证书）。

### 6.2 数据持久化规范（`appdata_root()`）

扩展应用的全部持久化数据必须写入 `kit.config.appdata_root()`（位于 `/userdata` 分区），**严禁写入 `rootfs` 或应用安装目录**：

```python
from pathlib import Path
from kit.config import appdata_root

data_dir = Path(appdata_root()) / self.id  # 默认 /userdata/local/appdata/<app_id>
data_dir.mkdir(parents=True, exist_ok=True)
```

不同目录在升级与 OTA 下的生命周期约束如下：

| 目录路径 | 所属分区 | 应用升级后 | 系统固件 OTA 后 | 用途约束 |
|---|---|---|---|---|
| `/userdata/local/appdata/<app_id>/`（`appdata_root()`） | `/userdata` | **保留** | **保留** | **唯一推荐持久化目录**：存放用户配置、设备 Token、离线告警/抓拍队列、OTA 状态日志 |
| `/userdata/local/apps/<app_id>/` | `/userdata` | **整目录替换清空** | 保留 | 只读代码与包内资源，禁止写入运行期状态 |
| `/tmp` | 内存/临时目录 | 重启清空 | 重启清空 | 仅作临时下载缓存 |
| `/`、`/etc`、`/oem`、`rootfs` 其余路径 | `rootfs` | 不变 | **整分区覆盖重置** | 禁止扩展应用写入业务状态或凭据 |

> 仅当调用 `DELETE /api/app-center/v1/apps/<app_id>?purge_data=true` 显式清理数据时，`appmgr` 才会删除 `/userdata/local/appdata/<app_id>/`。

### 6.3 断网可靠队列实践建议

`kit/adapters/output_sink.py` 内置的 `HttpChannel`（默认内存有界队列 32 条、满队丢弃最旧）与 `MqttChannel`（断网时消息直接丢弃、不落盘，且公开 `publish()` 返回 `None`，调用方无法通过返回值判断投递是否成功）适用于实时遥测，**不提供跨断网/跨重启的磁盘持久化保障**。对于不能丢失的告警事件与抓拍图片，应在应用内基于 `appdata_root()` 实现落盘补传队列：
- 写入采用「临时文件 → `flush` + `os.fsync` → `os.replace` 原子重命名 → 对目标目录执行 `fsync`（首次创建数据目录时同步必要父目录）」，待目录同步完成后才将记录视为持久化成功，防止断电导致刚落盘的目录项丢失；
- 校验磁盘配额上限（如总字节与最大条数）避免撑满 `/userdata`；
- 参考实现见 [`apps/cvsprout-link/transport.py`](../../apps/cvsprout-link/transport.py) 与 [`apps/cvsprout-link/app.py`](../../apps/cvsprout-link/app.py)。
