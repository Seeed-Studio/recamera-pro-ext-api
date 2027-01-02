# 13 · 跨公网远程视频与双向语音对讲（WebRTC Intercom）

纯 Go 零 CGO（`CGO_ENABLED=0`）参考示例，面向 reCamera Pro（RV1126B / aarch64）实现：

1. **零重编 H.264 视频上行**：通过 RTSP-over-TCP 直拉本机 `rkipc` 已硬件编码的码流（默认 `rtsp://127.0.0.1:5554/live/1`，可配为主流 `/live/0`），提取 H.264 NAL units 直接打包发送给 Pion WebRTC，**不调用固件 `/usr/bin/ffmpeg` 做软件重编码**。
2. **带 AEC 的双向语音对讲（纯 Go G.711 PCMU/PCMA）**：
   - 上行拾音：受控子进程（参数数组，禁 shell）按需读取 ALSA 共享 VQE/AEC 节点 `arecord -D ai_asr_vqe -f S16_LE -r 16000 -c 1 -t raw -q --buffer-time=40000 --period-time=10000` → 15 抽头（14 阶）抗混叠低通 FIR 2:1 降采样至 8 kHz → 纯 Go ITU-T G.711 μ-law (`audio/PCMU`) 编码推流；
   - 下行播音：监听远端 `audio/PCMU`（兼容 `audio/PCMA`，支持流内动态切换）音轨 → 纯 Go 解码为 8 kHz PCM → 线性插值 2x 上采样并复制为 `16 kHz / 2ch / S16_LE` → 受控子进程写入 `aplay -D hw:CARD=rockchiprv1126b,DEV=0 -f S16_LE -r 16000 -c 2 -t raw -q --buffer-time=40000 --period-time=10000`；
   - **单路活跃对讲互斥 + 静默/空闲自动释放 + 失败退避**：同一时刻仅允许一条对讲音轨（按唯一 token 授权）持有扬声器；断流或持续静默超过 3 秒时同时关闭 `aplay` 并释放逻辑占用，避免空占物理声卡；设备忙（`EBUSY`）时按指数退避避免高频拉起子进程。
3. **AI 结构化结果 DataChannel 透传**：订阅本机 Result Hub v2 WebSocket（默认 `ws://127.0.0.1:8125/ws/ai/results/v2`），输出保留 `schema_version` 与 `seq` 的精简 envelope 子集，经名为 `ai-results` 的 WebRTC DataChannel 推给远端客户端，并对慢消费者按缓冲水位丢弃可替代的 `frame` 更新、保留 `event`/`status`/`source_invalidated` 控制消息。
4. **安全默认信令与 NAT 穿透**：内置最小 HTTP/JSON SDP Offer/Answer 信令，默认仅监听 `127.0.0.1:8095`；若绑定非回环地址则**强制要求 `--auth-token` / `WEBRTC_AUTH_TOKEN`**；支持 `--stun` 与 `--turn`（含用户名/密钥）配置。

## 数据流架构

```
reCamera Pro (RV1126B, ARM64)                                      远端手机 / 浏览器 / SFU
─────────────────────────────────────────────────────────────────────────────────────────────
rkipc 硬件编码 (:5554/live/1) ──[RTSP/TCP, 零重编 H.264 NAL]──▶┐
                                                               │
arecord -D ai_asr_vqe (16k/1ch) ─[FIR 2:1 + G.711 PCMU]───────▶├──▶ Pion WebRTC (ICE/STUN/TURN) ──▶ 视频 + 监听
                                                               │          │
Result Hub v2 (127.0.0.1:8125) ──[WS raw -> 精简子集 JSON]────▶┘          ├── DataChannel "ai-results" ─▶ 原生自绘框/告警
                                                                          │
aplay -D hw:CARD=rockchiprv1126b,DEV=0 ◀─[2x 插值 16k/2ch]◀──[G.711 解码]◀─┴── 远端麦克风音轨 (PCMU/PCMA)
      (单路 token 互斥 + 3s 静默/空闲释放 + EBUSY 退避)
```

> **关于 Result Hub v2 端口**：依据 `market/appmgr/paths.py` 与 `docs/guide/result-hub-v2.md`，Result Hub v2 本机回环端口为 **`127.0.0.1:8125`**（外部经 nginx `/ws/ai/results/v2` 反代至 8125；`127.0.0.1:8130` 是 `appmgr` HTTP 管理 API）。如部署环境使用其他端口或需关闭 AI 透传，可通过 `--ai-ws-url` 覆盖（传空串禁用）。

## 关键架构取舍

### 1. 为何选 `ai_asr_vqe` 与零重编 RTSP
- **零重编视频**：RV1126B 的视频硬编码由 `rkipc` 持有；调用固件 `/usr/bin/ffmpeg` 做软件重编码会打满 CPU 并增加延迟。本示例通过 `gortsplib/v4` 拉取 `rkipc` 已编好的 H.264 码流，解析源 SPS 并在协商期核对 `profile-level-id` 兼容性，每次 RTSP 重连清空旧参数集与解码状态，确保新接入客户端始终从有效 SPS/PPS + IDR 开始解码。
- **相机编码参数要求**：`rkipc` 子码流（`/live/1`）或主码流（`/live/0`）须配置为 **H.264（Baseline / Main / High，level ≤ 4.0）**；不支持 H.265 直转。若远端仅接受较低 profile/level，协商会显式报错而不是黑屏静默失败。
- **回声消除（AEC）**：普通 `ai_asr` 是未经过 VQE 的原始 4 通道麦克风数据；双向对讲时扬声器声音会回灌进麦克风。默认指向带 VQE/AEC 的 `ai_asr_vqe` 节点，同时保留 `--alsa-capture` 供不同固件调整。

### 2. 为何暂需关闭 Vigil `dSound`
- 物理扬声器节点 `hw:CARD=rockchiprv1126b,DEV=0` 在内核 ALSA 层面为**独占设备**（未走 dmix）。若固件侧 Vigil 的 `dSound` 提示音服务同时打开同一物理设备，双向对讲的 `aplay` 会收到 `Device or resource busy (EBUSY)`。
- 在固件开放统一混音或音频仲裁服务前，启用本示例对讲功能时需先关闭 Vigil `dSound`；本进程在 3 秒无声/静默或对端断开后会立即关闭 `aplay` 并释放逻辑占用，且在重启 `aplay` 前串行等待前一个进程退出，避免自身重叠打开。

### 3. 为何默认 G.711 PCMU，以及如何升级 16 kHz Opus
- **默认 G.711 PCMU（8 kHz）**：作为 RFC 7874 规定的 WebRTC 必选音频编解码之一，被主流桌面/移动浏览器及常见 WebRTC SDK/SFU 原生支持；抗混叠降采样 + μ-law/A-law 编解码全部纯 Go 实现，**零 CGO、零 libopus 交叉编译依赖**，一条命令即可产出静态 ARM64 ELF。
- **升级 16 kHz Opus 的替换点**（已在代码中标注）：
  1. `pkg/codec/g711.go`：替换为 Opus 编码器/解码器（如 CGO 链接 `libopus` 或纯 Go Opus 编码库）；
  2. `pkg/audio/alsa.go`：`Capture.runOnce` 直接编码 16 kHz `pcm16k`，`Speaker.WriteG711` 解码为 16 kHz 立体声；
  3. `pkg/rtc/manager.go`：`registerCodecs` 注册 `webrtc.MimeTypeOpus`（`ClockRate: 48000, Channels: 2`），音轨改用 `webrtc.MimeTypeOpus`。

## 目录结构

| 路径 | 职责 |
|---|---|
| `cmd/webrtc-intercom/main.go` | 入口、`net.Listen` + `--ready-fd` 就绪握手、信号捕获与非零错误退出 |
| `pkg/config/` | CLI 参数、环境变量密钥（`WEBRTC_AUTH_TOKEN`、`WEBRTC_TURN_CREDENTIAL`）与安全校验 |
| `pkg/codec/` | 纯 Go ITU-T G.711 μ-law/A-law、15 抽头（14 阶）抗混叠 16k→8k 降采样、8k→16k 立体声插值 |
| `pkg/video/` | 零重编 RTSP-over-TCP H.264 拉流、逐包 PTS 解码、SPS/PPS 校验与重连状态复位 |
| `pkg/audio/` | `arecord` 按需拾音、`aplay` 单路 token 互斥播音、静默/空闲释放、串行回收与失败退避 |
| `pkg/aihub/` | Result Hub v2 WebSocket 订阅、保留 `schema_version`/`seq` 的精简子集与断线退避重连 |
| `pkg/rtc/` | Pion WebRTC PeerConnection 管理、建连超时、DataChannel 水位背压与并发安全关闭 |
| `pkg/signaling/` | 最小 HTTP/JSON 信令（`/api/webrtc/offer`、`/api/webrtc/hangup`、`/healthz`）与常量时间 Bearer 鉴权 |
| `web/index.html` | 零外部依赖局域网调试页（含 `http://` 安全上下文提示、按源叠加与失效清除、失败自动释放麦克风） |
| `app_wrapper/` | App Center 集成模板（`manifest.json` v2 + `app.py` 托管包根 `run` 二进制与单测） |

## 构建与单测

需要 Go 1.24+（纯 Go 零 CGO，宿主机无需 ARM64 C 交叉编译器）：

```sh
cd examples/13-webrtc-intercom

# 运行 Go 竞态检测单元测试
make test

# 一键交叉编译 ARM64 静态二进制（产出 dist/webrtc-intercom-linux-arm64）
make build-arm64
file dist/webrtc-intercom-linux-arm64
# 期望: ELF 64-bit LSB executable, ARM aarch64, ..., statically linked
```

## 运行与接入云端信令 / TURN

### 1. 推送至设备并以回环默认模式启动

```sh
# 开发机推送并重命名为 /tmp/webrtc-intercom
scp dist/webrtc-intercom-linux-arm64 root@<设备IP>:/tmp/webrtc-intercom
scp -r web root@<设备IP>:/tmp/webrtc-web

# 设备端启动（默认仅监听 127.0.0.1:8095）
ssh root@<设备IP> 'chmod +x /tmp/webrtc-intercom && /tmp/webrtc-intercom \
  --listen 127.0.0.1:8095 \
  --rtsp-url rtsp://127.0.0.1:5554/live/1 \
  --ai-ws-url ws://127.0.0.1:8125/ws/ai/results/v2 \
  --web-dir /tmp/webrtc-web'
```

### 2. 跨公网 / 局域网启动（必须设置 Bearer Token + STUN/TURN）

```sh
export WEBRTC_AUTH_TOKEN="replace-with-strong-random-token"
export WEBRTC_TURN_CREDENTIAL="replace-with-turn-password"

/tmp/webrtc-intercom \
  --listen 0.0.0.0:8095 \
  --stun stun:stun.l.google.com:19302 \
  --turn turn:turn.example.com:3478?transport=udp \
  --turn-username cam01 \
  --web-dir /tmp/webrtc-web
```

- **局域网调试浏览器限制**：浏览器仅在 `https://` 或 `http://127.0.0.1`（安全上下文）下允许 `getUserMedia()` 采集本机麦克风；直接用 `http://<设备IP>:8095` 打开 `web/index.html` 时页面会显示提示，此时仍可观看视频、听摄像头麦克风及查看 AI 叠加框，需通过 nginx HTTPS 反代或 SSH 端口转发到 `127.0.0.1` 才能测试浏览器对讲。
- **替换为自家云端 WSS 信令 / SFU**：生产环境无需将设备 HTTP 端口暴露公网——可将 `pkg/signaling/server.go` 与 `cmd/webrtc-intercom/main.go` 中的 HTTP 监听与退出生命周期替换为出站 WSS 信令客户端，收到远端 Offer 后调用 `rtc.Manager.HandleOffer(ctx, offer)` 并将 Answer SDP 回传云端（TURN 凭证建议改为云端动态下发的短期 HMAC 凭证）。

## App Center 集成模板（`app_wrapper/`）

`app_wrapper/` 演示如何将编译好的静态 ARM64 二进制作为托管应用打包进 App Center（不占 NPU、不占 `camera.frames`）：

- **可执行文件落位为包根 `run`**：`market/appmgr/installer.py` 的 `_set_extracted_modes()` 仅对包根 `run` 与 `*.py` 保留 `0755` 权限（其余文件为 `0644`），因此 `make stage-app-wrapper` 将静态 ARM64 二进制复制到 `app_wrapper/run`，`app.py` 仍在 `manifest.json` 中作为 `entry: "app.py"` 由 `appmgr` 启动，并在 `prepare_runtime()` 中通过 `--ready-fd` 完成子进程就绪握手后才向 `appmgr` 上报 READY。
- **应用 ID 同步**：`app.py` 启动时自动读取同目录 `manifest.json` 的 `id`（覆盖默认常量），改包名时只需修改 `manifest.json` 的 `id` / `author` / `release.sequence`。

```sh
# 1. 交叉编译并暂存至 app_wrapper/run（已被 .gitignore 忽略，不提交入库）
make stage-app-wrapper

# 2. 仓库根目录运行 manifest v2 与包装器生命周期单测
uv run pytest examples/13-webrtc-intercom/app_wrapper/test_app_wrapper.py -v
```

运行时配置可在 App Center 参数面板填写，也可写入 `<appdata_root()>/<id>/webrtc.json`（显式 `{"ai_ws_url": ""}` 可关闭 AI 透传；格式错误或未知键会显式报错而不打印密钥；敏感令牌经环境变量传给子进程，不出现在命令行参数中）。

## 验证状态与真机检查清单

- **宿主机已完成验证**：
  - `make test`（`go test -race -count=1 -v ./...`）全部通过，覆盖 G.711 μ-law/A-law、16k↔8k 重采样、单路对讲 token 互斥、静默/空闲释放、失败退避、按需拾音回收、分片 IDR 时间戳与变帧率、RTSP 重连复位、H.264 profile/level 校验、Result Hub v2 `schema_version`/`seq=0` 保留与断线重连、Pion WebRTC 并发关闭、建连超时、DataChannel 水位背压、以及信令鉴权与写失败清理；
  - `make build-arm64` 实测产出静态链接 `ARM aarch64` ELF；
  - `uv run pytest examples/13-webrtc-intercom/app_wrapper/test_app_wrapper.py` 验证 `manifest.json` v2 校验、安装器 `0755` 权限保留、`prepare_runtime()` `--ready-fd` 握手、`webrtc.json` 覆盖与异常清理；`python3 -m py_compile` 通过。
- **待目标板真机验证项**（尚未在 RV1126B 实机或公网 TURN 实测）：
  1. 推送 `dist/webrtc-intercom-linux-arm64` 至设备 `/tmp/webrtc-intercom` 并以 root 启动；
  2. 确认 `/etc/asound.conf` 中 `ai_asr_vqe` 节点存在且双讲无持续回声啸叫；
  3. 关闭 Vigil `dSound` 后验证浏览器/App 端对讲播音无 `EBUSY`：3 秒静默后 `aplay` 退出且扬声器所有权释放（再次说话可无缝恢复对讲，另一客户端可接管）；最后一位监听/对讲客户端断开后 `ps` 无残留 `aplay` 与 `arecord`；
  4. 公网 4G/5G + TURN 中继下实测端到端视频延迟、首帧 IDR 时间与 DataChannel 叠加框同步。
