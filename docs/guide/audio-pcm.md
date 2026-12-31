# 音频接入：共享 VQE/AEC 采集、原始 PCM 与扬声器输出

> 适用固件：reCamera Pro（RV1126B）。事实来源：固件内 ALSA 配置 `/etc/asound.conf`、v1.3.x（核对基线 v1.3.9 固件源码与 V1.3.4 真机 2026-12-31 实测）内建 `recamera_vqe`（`project/app/recamera_vqe` commit `a5aa892`，含 `rkaudio-vqe-loopbackd` + `snd-aloop`）、原厂 AEC 实测提交 `b128790`（2026-09-29）、内核 DTS（`sysdrv/source/kernel` commit `9148c4596d0c`，`rv1126b-recamera2-extboard-{0,1}.dts`）及 `recamera_ipc`（commit `284ab84`）。注：上述固件源码位于独立固件仓库，未随本外部扩展 API 仓库分发。

## 固件版本差异总览（V1.0.10 及以前 vs v1.3.x）

reCamera Pro 的音频软件架构在 **V1.0.10 及以前** 与 **v1.3.x（含 v1.3.9）** 之间有本质变化，接入前须先确认目标设备固件版本：

| 维度 | 旧版固件（V1.0.10 及以前） | v1.3.x 固件（含 v1.3.9） |
|---|---|---|
| **系统级 VQE/AEC 服务** | 无；VQE 仅在 `rkipc` 内部 `RK_MPI_AI` 链路运行，不对第三方开放 | 默认编入 `recamera_vqe`（`S34rkaudio-vqe-loopbackd` + `snd-aloop`），向具备访问权限的进程提供共享 VQE/AEC 采集 |
| **推荐第三方采集 PCM** | `ai_asr`（4 通道原始麦克风 + 参考通道，无 VQE） | **`ai_asr_vqe`** / **`ai_kws_vqe`**（16 kHz / S16_LE，带 AEC/BF/ANR/AGC）；`ai_asr` 仍保留用于原始多通道采集 |
| **硬件播放参考回采（ch4）** | 历史上因 SSH `admin` 权限受阻未实测 | 固件 DTS 与真机实测均确认已接通；原厂提交 `b128790` 记录约 235 ms 超前，V1.3.4 真机实测参考与麦克风近同步（`<1 ms`），均由 VQE `delay` 模块自适应处理 |
| **扬声器输出节点** | 未在旧文档中覆盖 | `hw:CARD=rockchiprv1126b,DEV=0`（`16 kHz / 2ch / S16_LE`，板载 NS4150B 功放经 `GPIO6_PB2` 使能），播放侧无 `dmix` |
| **麦克风增益与 VQE 配置** | 随 `rootfs` 默认配置 | 可选覆写文件 `/userdata/config/rkaudio-mixer.conf`（默认不存在，由 `S12rkaudio-mixer` 下发默认增益）；VQE JSON 位于 `rootfs` 的 `/oem/usr/share/rkaudio/` |

## 采集 PCM 清单与选择

### v1.3.x 共享 VQE/AEC 采集 PCM（推荐）

v1.3.x 固件通过 `rkaudio-vqe-loopbackd` 维护全系统唯一的 `librkaudio_vqe.so` 算法实例，经 `snd-aloop` 与 ALSA `dsnoop`（`vqe_loopback_shared`）及租约门控 `rkaudio_vqe_gate` 向多进程分发处理后的音频（**16 kHz / S16_LE**，客户端退出后保留 **3 秒**租约宽限期以维持 AEC 收敛状态）：

| PCM 名 | 通道形态 | 占用方 / 用途 | 说明 |
|---|---|---|---|
| `ai_asr_vqe` | VQE 单声道复制为立体声（外层带 `plug`） | **第三方 ASR / 语音交互 / 双向对讲上行** | **v1.3.x 推荐** |
| `ai_kws_vqe` | VQE 单声道（外层带 `plug`） | 唤醒词 / 仅需单声道的第三方客户端 | v1.3.x 可用 |
| `ai_main_vqe` | VQE 单声道复制为立体声（外层带 `plug`） | `rkipc`（通过 `/cgi-bin/entry.cgi/audio/enhance` 开启音频增强后使用） | 官方主程序使用，勿与业务混用命名 |
| `ai_debug_vqe` | 同 `ai_asr_vqe` | 调试录音用 | v1.3.x 可用 |
| `recamera_default_capture` | 同 `ai_asr_vqe` | `pcm.!default` 默认采集端 | 默认捕获路由 |

### 原始未处理 4 通道采集 PCM（V1.0.10 仅有此路径；v1.3.x 仍保留）

硬件 6 通道采集通过 ALSA `dsnoop`（`mic_hw_shared`，`ipc_key 2026`）共享给以下原始 PCM（无 VQE）：

| PCM 名 | 占用方 | 说明 |
|---|---|---|
| `ai_main` | `rkipc`（未开启 `/audio/enhance` 时默认使用） | 请勿占用 |
| `ai_kws` | `acousticslabd`（官方声音/关键词检测服务） | 请勿占用 |
| `ai_asr` | **第三方原始 4 通道采集**（需自研算法/波束成形/自定义 AEC 时使用） | 原始信号推荐 |
| `ai_debug` | 调试录音用 | 可用 |

第三方进程使用 `arecord -D ai_asr_vqe`（v1.3.x 带 VQE）或 `arecord -D ai_asr`（原始 4 通道）即可采集麦克风 PCM，**无需停止 `rkipc`，也不与官方采集冲突**。

## 前置条件

- 能在设备上运行进程（SSH root 登录或经 `appmgr` 部署的扩展应用）。
- **权限分层（已真机核实）**：
  - **原始采集 PCM（`ai_asr` / `ai_debug`）**：`dsnoop` 的 IPC 权限虽为 `0666`，但客户端仍需打开硬件节点 `/dev/snd/pcmC*D0c` 与 `/dev/snd/controlC*`，实测权限为 `root:audio 0660`，因此**需要 `root` 或 `audio` 组权限**。非 `audio` 组的普通 SSH 用户（如 `admin`，uid 1000）打开会失败（`Cannot get card index` / `no soundcards found`）。
  - **v1.3.x 共享 VQE 采集 PCM（`ai_asr_vqe` / `ai_kws_vqe` / `ai_main_vqe`）**：打开 VQE 节点需连接门控守护进程 `/run/rkaudio/vqe-control.sock`，V1.3.4 真机实测该 socket 权限为 **`root:root 0660`（`srw-rw----`）**，仅加入 `audio` 组不足以打开 VQE 节点，进程需以 `root` 身份（或具备 `root` 组读写权限）运行。
  - 经 `appmgr` 启动的扩展进程默认以 `root` 运行，可直接访问 `/dev/snd` 与 `/run/rkaudio/vqe-control.sock`。
- **声卡编号注意**：v1.3.x 加载 `snd-aloop` 后，实机声卡编号可能为 `card 0: Loopback`、`card 1: rockchiprv1126b`（硬件播放/采集节点对应 `/dev/snd/pcmC1D0p` / `pcmC1D0c`）。客户端应始终按卡名（`CARD=rockchiprv1126b`）或命名 PCM（`ai_asr_vqe` / `ai_asr`）打开，不要硬编码 `hw:0,0`。
- 若使用 Python 采集，可直接用 `subprocess` 调用设备自带的 `arecord`（alsa-utils），或使用 `pyalsaaudio`。

## 采集架构与信号参数

### v1.3.x 共享 VQE/AEC 链路

1. **硬件声卡拓扑**：双麦克风（I2C1 `0x32` 的 ES7202 双麦 PDM ADC，`rockchip,always-on` 保持 MCLK 常开以抑制起录瞬态噪声）与片上 DSM 播放参考回采经 `rockchip,multi-dais` 合并为统一声卡 `rockchiprv1126b`（6 通道采集 / 2 通道播放）。
2. **数据流**：
   `hw:CARD=rockchiprv1126b,DEV=0`（6ch / 16 kHz / S16_LE）→ `mic_hw_shared`（`dsnoop`, `ipc_key 2026`）→ `ai_2mic_2ref`（`route`: `[Mic1, Mic2, Ref, Ref]`）→ `rkaudio_vqe_internal`（由 `S34rkaudio-vqe-loopbackd` 监听 `/run/rkaudio/vqe-control.sock` 按需维护唯一 `librkaudio_vqe.so` 实例，256 帧 / 16 ms）→ `hw:CARD=Loopback,DEV=0` → `vqe_loopback_shared`（`dsnoop`, `ipc_key 2088`, `hw:CARD=Loopback,DEV=1,0`）→ `rkaudio_vqe_gate`（退出后保留 **3 秒**宽限期）→ `ai_asr_vqe` / `ai_main_vqe` / `ai_kws_vqe`。
3. **默认启用的算法模块**：默认配置 `/oem/usr/share/rkaudio/config_aivqe_2mic2ref_54mm_asr_v7.json` 开启 **`aec` + `delay`（`MaxFrame=16`，覆盖 256 ms）+ `fastaec` + `bf`（双麦波束成形）+ `anr` + `agc` + `doa`**。
4. **回声消除实测数据与已知边界**：
   - **硬件参考通路与时延**：硬件 `ch4` 播放参考回采已在内核驱动与 `asound.conf` 中接通（经 `ai_2mic_2ref` 映射至 `ai_asr` 输出 `ch2`/`ch3`）。原厂 `recamera_vqe` 提交 `b128790`（2026-09-29）在单向 Chirp 测试中记录参考信号超前约 235 ms，开启 `delay` 模块后回声衰减从 `-0.1 dB` 提升至 **`+14.4 ~ +14.6 dB`**（间隙残余噪声 `-17.5 dB` → `-30.1 dB`）；在 **V1.3.4 真机（2026-12-31）** 实测中，10 ms RMS 包络起止与互相关显示参考通道（`ai_asr` `ch2`）与 `mic1`/`mic2` **近同步（时延 `<1 ms`）**，未复现 ~235 ms 偏斜（可能随固件/驱动构建批次变化，`delay.MaxFrame=16` 可自适应覆盖）。
   - **V1.3.4 整机外壳同步并发实测（默认配置 `aes: disable`）**：保持默认 VQE 配置（`aec/fastaec/bf/anr/agc: enable`，`aes: disable`，`agc.max_gain: 25`），以 `dsnoop` 同步并发录制 `ai_asr`（raw 4ch）与 `ai_asr_vqe`（VQE 1ch）同时经扬声器播放 300–3400 Hz 扫频调幅激励音，在 `DAC Digital` **50%（`255`, `0.00 dB`）/ 60%（`306`）/ 85%（`434`）** 三档音量下实测：
     - 收敛后 **ERLE = `+8.83 ~ +9.61 dB`**（相对 Mic1：50% `+9.05 dB`、60% `+9.61 dB`、85% `+8.83 dB`）；
     - 全过程**零数字削波（`clip_samples = 0`）**，播放结束后尾随静音迅速衰减，**无持续高频自激/啸叫**。
   - **重要边界**：当前默认 VQE 配置中 **`aes`（非线性残余回声抑制）为关闭状态**，且 `DAC Digital` 超过 `255`（50%）后硬件参考与声学通路进入饱和/非线性限幅区，制约纯线性 AEC 上限；真实远端人声大音量全双工双讲主观听感仍建议在目标部署外壳形态下复测。

### 原始 4 通道链路（`ai_asr` / 旧版固件）

三层结构：

1. **`mic_hw_shared`（dsnoop 层）**：共享 `hw:CARD=rockchiprv1126b,DEV=0`（旧配置写 `hw:0,0`），固定 **6 通道 / 16000 Hz / S16_LE**，period 1024、buffer 4096 帧。当前固件共享采集链路的源采样率固定为 **16 kHz**。
2. **`ai_2mic_2ref`（route 层）**：将 6 路硬件采集通道映射为 4 路输出：

   | 输出通道 | 来源硬件通道 | 含义 |
   |---|---|---|
   | ch0 | hw ch0 | Mic 1 |
   | ch1 | hw ch2 | Mic 2 |
   | ch2 | hw ch4 | 硬件播放参考通道（Reference） |
   | ch3 | hw ch4 | 硬件播放参考通道复制（Reference Fill） |

3. **`ai_main`/`ai_kws`/`ai_asr`/`ai_debug`（plug 层）**：均 slave 到 `ai_2mic_2ref`，命名用于区分打开者。

原生（零重采样）原始 4 通道参数：

```
rate=16000  format=S16_LE  channels=4
```

## 采集接入示例

### 命令行（推荐先验证链路）

```sh
# v1.3.x：采集带 AEC/BF/ANR/AGC 的 VQE 音频（16 kHz / S16_LE）
arecord -D ai_asr_vqe -f S16_LE -r 16000 -c 1 -d 5 /tmp/test_vqe.wav

# 或直接用单声道 VQE 节点
arecord -D ai_kws_vqe -f S16_LE -r 16000 -c 1 -d 5 /tmp/test_kws_vqe.wav

# 旧版固件或需自研多麦/AEC 算法：原始 4 通道采集（ch0=Mic1, ch1=Mic2, ch2/ch3=hw ch4 参考）
arecord -D ai_asr -f S16_LE -r 16000 -c 4 -d 5 /tmp/test_4ch.wav
```

不要请求高于 16 kHz 的采样率（如 `-r 48000`）：当前固件共享采集链路源固定为 16 kHz，`plug` 层软件插值只会增加 CPU 开销，不增加高频信息。

### Python（`subprocess` + `arecord`，仅需 NumPy，无需 `pyalsaaudio`）

```python
import subprocess, numpy as np

# v1.3.x 推荐：直接读取 VQE 处理后的 16 kHz 单声道语音
RATE = 16000
proc = subprocess.Popen(
    ["arecord", "-D", "ai_asr_vqe", "-f", "S16_LE",
     "-r", str(RATE), "-c", "1", "-t", "raw", "-q"],
    stdout=subprocess.PIPE)

CHUNK = RATE // 10  # 100 ms
while True:
    raw = proc.stdout.read(CHUNK * 2)  # S16_LE = 2 bytes/sample
    if not raw:
        break
    speech = np.frombuffer(raw, dtype=np.int16)
    # ... feed ASR / WebRTC uplink ...
```

若需在旧版固件或自研算法中读取原始 4 通道，可将 `-D` 改为 `ai_asr`、`-c` 改为 `4`，读取 `CHUNK * 4 * 2` 字节后 `reshape(-1, 4)`，其中 `pcm[:, 0]` 为 Mic1、`pcm[:, 1]` 为 Mic2、`pcm[:, 2]` 为硬件播放参考信号。

### Python（`pyalsaaudio`）

```python
import alsaaudio

# v1.3.x VQE 节点（单声道 16 kHz S16_LE）
pcm = alsaaudio.PCM(alsaaudio.PCM_CAPTURE, device="ai_asr_vqe",
                    rate=16000, channels=1,
                    format=alsaaudio.PCM_FORMAT_S16_LE, periodsize=256)
while True:
    n, data = pcm.read()
```

## 扬声器输出、音量控制与播放并发约束

### 硬件与 ALSA 播放节点

- **硬件通路**：RV1126B 片上数字 Sigma-Delta DAC（`&acdcdig_dsm`）通过 `RN`/`RP` 差分引脚驱动板载 **NS4150B** 功放；功放使能脚为 **`GPIO6_PB2`**（`pa-ctl-gpios`，播放时由内核 `snd_soc_rk_dsm` 自动开关），音频总供电 `vcc_audio` 由 `GPIO6_PB3` 控制。
- **物理播放节点**：`hw:CARD=rockchiprv1126b,DEV=0`（也是 v1.3.9 `asound.conf` 中 `pcm.!default` 的 `playback.pcm`）。
- **原生播放格式**：**`16 kHz / 2ch / S16_LE`**（对应固件 `recamera_ipc/common/vigil_device_support/src/sound_playback.c`）。当前 `asound.conf` 播放侧直接绑定裸硬件节点，外层未包 `plug`，客户端写入 `hw:CARD=rockchiprv1126b,DEV=0` 时须自行匹配硬件格式（如将单声道语音复制到双声道 16 kHz S16_LE）：

```sh
# 播放 16 kHz / 2ch / S16_LE 音频（如需在设备被占用时立即失败而非阻塞等待，加 -N / --nonblock）
aplay -D hw:CARD=rockchiprv1126b,DEV=0 -f S16_LE -r 16000 -c 2 /tmp/prompt_16k_2ch.wav
```

### 音量与功放控制（`amixer`）

通过 `amixer -c rockchiprv1126b` 读写声卡混音器控件，**务必注意 ALSA simple control 命名、有效线性区间与枚举值大小写（V1.3.4 真机实测确认）**：

- **数字音量控件：`'DAC Digital'`**
  - 内核底层控制名（`amixer controls`）为 `DAC Digital Volume`，但 ALSA simple mixer（`scontrols` / `sget` / `sset`）会剥离 `Volume` 后缀，**必须传 `'DAC Digital'`**（传 `'DAC Digital Volume'` 会返回 `exit 1: Unable to find simple control`）。
  - 实测范围 `Limits: 0 - 510`，默认 **`255 [50%] [0.00dB]`**。**有效线性控制区间为 `0..255`（0%–50%，对应 `-95.6 ~ 0.00 dB`）**；超过 `255`（>50%）进入数字过驱，驱动 TLV 会报告异常 dB 值（如 `60%` 报 `[191.25dB]`、`85%` 报 `[671.25dB]`），且参考通道在 60% 即接近饱和（`-5.68 dBFS` vs 85% `-5.21 dBFS`）。建议应用侧将音量映射限定在 `0..255`（0%–50%）。
- **功放开关控件：`'Power Amplifier'`**
  - 类型为 **ALSA `enum`**（`Capabilities: enum`，`Items: 'Off' 'On'`），不是 `pswitch`；`amixer sset` **大小写敏感，须传 `'On'` 或 `'Off'`**（传全小写 `on`/`off` 会返回 `exit 1: amixer: Invalid command!`）。
  - **内核自动复位行为**：`snd_soc_rk_dsm` 驱动在播放流（如 `aplay`）关闭后，**会自动将 `'Power Amplifier'` 复位为 `'Off'`**。应用层不要假定 PA 状态会在播完后保持 `'On'`，若需跟踪状态应以实际 `sget` 读回为准。

```sh
# 查看当前声卡 simple controls 与取值范围
amixer -c rockchiprv1126b scontrols
amixer -c rockchiprv1126b sget 'DAC Digital'
amixer -c rockchiprv1126b sget 'Power Amplifier'

# 示例：在有效线性区间 0..255 (0%..50%) 内调整数字音量（255 = 50% = 0.00 dB）
amixer -c rockchiprv1126b sset 'DAC Digital' 255
amixer -c rockchiprv1126b sset 'DAC Digital' 40%

# 示例：手动切换功放（大小写敏感，须传 'On' 或 'Off'；播放流关闭后内核驱动会自动复位为 'Off'）
amixer -c rockchiprv1126b sset 'Power Amplifier' 'On'
amixer -c rockchiprv1126b sset 'Power Amplifier' 'Off'
```

### 播放侧无 `dmix` 的并发约束

- 当前 v1.3.x `asound.conf` 中播放侧**未配置 `dmix` 软件混音**，`hw:CARD=rockchiprv1126b,DEV=0` 为**单进程独占**。两个进程同时打开播放设备时，非阻塞打开（如 `SND_PCM_NONBLOCK` 或 `aplay -N`）会立即返回 `Device or resource busy`（`EBUSY`），默认阻塞打开则会等待直至前序句柄释放（具体等待/错误行为以目标固件实测为准）。
- 按 v1.3.9 固件服务源码（`recamera_ipc` / `recamera_services`）及 V1.3.4 真机核查，日常关闭 Vigil 告警规则的 `dSound`（本地告警提示音）时，固件默认服务中无常驻后台进程持续占用扬声器（按键恢复出厂提示音仅在长按复位时触发）；实际整机部署仍建议上机确认无额外服务占用 `/dev/snd/pcmC*D0p`。
- 应用内若同时存在多路播报需求（例如远程对讲下行语音 + 本地 TTS 提示音 + 告警音），**必须在同一应用进程内统一持有播放句柄并做优先级仲裁或软件混音**；混音时应做限幅/防削波处理，避免功放非线性失真破坏 AEC 收敛。

## 配置持久化与跨 OTA 约束

- **麦克风增益与可选持久化文件**：v1.3.x 开机脚本 `S12rkaudio-mixer` **默认不依赖外部配置文件**，直接下发内置声学默认增益（V1.3.4 实测为 `PDM0 Gain Volume 0 = 87`、`ES7202_PDM_ADC_1 PGA1_setting = 3`、`PGA2_setting = 3`）；`/userdata/config/rkaudio-mixer.conf` 为**可选覆写文件（出厂默认不存在）**，若创建并写入自定义配置则位于 `/userdata`，**跨系统固件 OTA 保留**。
- **VQE 参数文件位置**：默认 VQE 参数 JSON 位于 **`/oem/usr/share/rkaudio/config_aivqe_2mic2ref_54mm_asr_v7.json`**。该路径属于 `rootfs`（`/oem`），**跨固件 OTA 升级会被整分区覆盖重置**；定制调参须纳入固件构建或通过受控机制管理，不能依赖手工就地修改长期生效。

## dsnoop 共享原理

普通 `hw:CARD=rockchiprv1126b,DEV=0` 采集句柄是独占的。`dsnoop` 在内核采集设备之上建立共享内存环形缓冲（硬件层 `ipc_key 2026`，v1.3.x VQE 环回层 `ipc_key 2088`），由首个打开者驱动底层读取，其余打开者各自独立消费游标，互不抢占。因此在 v1.3.x 上，`rkipc`（`ai_main` 或 `ai_main_vqe`）、`acousticslabd`（`ai_kws`）与第三方应用（`ai_asr_vqe` / `ai_asr`）可并发采集。

## 边界与限制

- **共享采集链路固定 16 kHz**：当前固件 `dsnoop` 共享采集层固定为 16000 Hz，更高采样率仅为 `plug` 软件插值。
- **VQE 全双工双讲边界**：默认配置关闭 `aes`；V1.3.4 整机实测 50%/60%/85% 音量下同步扫频激励收敛后 ERLE 为 `+8.83 ~ +9.61 dB`、零削波零啸叫，但大音量真实远端人声双讲主观听感与 `DAC Digital` 过驱区间行为仍建议在目标整机形态下复测。
- **无固件级播放混音与下行对讲 API**：`asound.conf` 播放侧无 `dmix`，且控制面 `/cgi-bin/entry.cgi/audio/*` 暂无远程播放或双向对讲接口（参见 [control-api.md](./control-api.md) §2.7）。
- **IPC 权限边界**：`dsnoop` IPC 为 `0666`，任何拥有 `/dev/snd` 访问权限的本机进程均可读取麦克风；多方共存部署时应注意隔离策略。

## 故障排查

| 现象 | 排查 |
|---|---|
| `Cannot get card index for 0` / `no soundcards found` / `audio open error: No such file or directory` | 首查权限：`/dev/snd/pcmC*D0c` 与 `/dev/snd/controlC*` 为 `root:audio 0660`（原始 `ai_asr` 需 `root` 或 `audio` 组），`/run/rkaudio/vqe-control.sock` 为 `root:root 0660`（VQE 节点需 `root` 身份或 `root` 组访问权限）；再执行 `cat /proc/asound/cards` 确认 `rockchiprv1126b`（及 v1.3.x 的 `Loopback`）已注册。`aplay -L` 不列出自定义 PCM，改用 `grep -nE 'pcm\.ai_' /etc/asound.conf` 核对 |
| `ai_asr_vqe` 不存在或打开失败 | 先查进程访问权限（`/run/rkaudio/vqe-control.sock` 为 `root:root 0660`，仅 `audio` 组不足）、固件版本是否为 v1.3.x、`/etc/asound.conf` 是否含 `ai_asr_vqe`，再检查 `rkaudio-vqe-loopbackd` 进程是否就绪；旧版固件（V1.0.10 及以前）需回退使用原始 `ai_asr` |
| 采集打开报 `Device or resource busy` | `ai_asr_vqe` / `ai_asr` 走 `dsnoop` 不会互相 busy；排查是否有进程直接独占打开了裸硬件采集 `hw:CARD=rockchiprv1126b,DEV=0` |
| 扬声器播放报 `Device or resource busy`（`EBUSY`）或阻塞卡住 | 播放侧无 `dmix`，同一时间只允许单进程打开（非阻塞打开报 `EBUSY`，默认阻塞打开会等待；可用 `aplay -N` 快速探测占用）。检查 Vigil `dSound` 或本应用内是否已有未关闭的播放句柄（可查 `/proc/*/fd` 指向 `/dev/snd/pcmC*D0p`），改为单进程内仲裁/混音 |
| 播放报格式不支持、无声或 `amixer` 报 `Unable to find simple control` / `Invalid command!` | 裸硬件节点要求 `16 kHz / 2ch / S16_LE`；`amixer -c rockchiprv1126b` 音量控件名为 `'DAC Digital'`（非 `'DAC Digital Volume'`，线性区间 `0..255`），功放控件 `'Power Amplifier'` 为 `enum`，大小写敏感须传 `'On'` 或 `'Off'` |
| 原始 `ai_asr` 采集下 ASR 效果差 | 确认未把 ch2/ch3（参考通道）混入语音输入；v1.3.x 优先改用 `ai_asr_vqe` |
