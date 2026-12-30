"use strict";
// The first entry in each pair is the default, regardless of browser locale.
const i18n = (() => {
  const messages = {
    language: ["Language", "语言"],
    connecting: ["Connecting", "连接中"],
    pause: ["Pause", "暂停"],
    resume: ["Resume", "恢复采集"],
    expand: ["Toggle large view", "切换大画面"],
    overlay: ["Overlay", "声像融合"],
    acoustic: ["Sound map", "声场分布"],
    sampling: ["Waiting for audio", "等待采样"],
    waitingVideo: ["Waiting for video", "等待视频"],
    mapLabel: ["Azimuth and elevation heatmap", "方位角和仰角热力图"],
    opacity: ["Heatmap opacity", "热图透明度"],
    align: ["Alignment ▾", "画面对齐 ▾"],
    source: ["Video source", "视频源"],
    auto: ["Auto · 4K first", "自动 · 优先 4K"],
    preview: ["Preview", "兼容预览"],
    fov: ["Horizontal FOV (°)", "水平视场角 °"],
    yaw: ["Azimuth offset (°)", "方位偏移 °"],
    pitch: ["Elevation offset (°)", "仰角偏移 °"],
    roll: ["Rotation (°)", "旋转 °"],
    delay: ["Video delay (ms)", "视频延时 ms"],
    mirror: ["Mirror sound map", "水平镜像声场"],
    resetView: ["Reset alignment", "重置对齐"],
    level: ["Peak level", "热点电平"],
    frequency: ["Frequency", "主频"],
    azimuth: ["Azimuth", "方位角"],
    elevation: ["Elevation", "仰角"],
    spectrum: ["Live spectrum", "实时频谱"],
    rms: ["Band level", "频段电平"],
    spectrumLabel: [
      "Spectrum from 0 to 40 kHz, level in dBFS",
      "0 至 40 kHz 频谱，纵轴 dBFS",
    ],
    settings: ["Imaging settings", "成像设置"],
    reset: ["Reset defaults", "恢复默认"],
    band: ["Frequency band", "成像频段"],
    low: ["Lower frequency limit", "频率下限"],
    high: ["Upper frequency limit", "频率上限"],
    full: ["Full band", "全频段"],
    trigger: ["Trigger threshold", "触发阈值"],
    contrast: ["Contrast threshold", "对比度门限"],
    denoise: ["Background suppression", "背景降噪"],
    learnHint: ["Learns background for 2 s", "开启后学习环境声 2 秒"],
    noData: ["Waiting for device data", "等待设备数据"],
    learn: ["Learning background", "正在学习背景"],
    noise: ["Noise suppressed", "背景已抑制"],
    weak: ["Low contrast", "对比度不足"],
    quiet: ["Below threshold", "低于触发阈值"],
    active: ["Located", "已定位"],
    error: ["Capture error", "采集异常"],
    detecting: ["Detecting array", "正在检测阵列"],
    paused: ["Paused", "已暂停"],
    measured: ["Measured", "实测"],
    learning: ["Keep quiet", "保持安静"],
    enabled: ["On", "已开启"],
    processing: ["Processing", "计算"],
    memory: ["Memory", "内存"],
    drops: ["Drops", "丢帧"],
    errors: ["Errors", "异常"],
    failed: ["Error", "异常"],
    reconnecting: ["Reconnecting", "重连中"],
    sync: ["Syncing", "时间匹配中"],
    outside: ["Out of view", "热点在视野外"],
    connectingMain: ["Connecting to 4K video…", "正在连接 4K 视频…"],
    connectingSub: ["Connecting to preview…", "正在连接兼容预览…"],
    fallback: ["Switching to preview…", "切换到兼容预览…"],
    videoRetry: ["Video interrupted. Reconnecting…", "视频中断，正在重连…"],
    subResolution: ["Preview · 640 × 360", "兼容 · 640 × 360"],
    videoLag: ["Video delayed…", "视频延迟…"],
    captureRetry: ["Capture failed. Retrying…", "采集失败，正在重试…"],
    arrayDetecting: ["Detecting 16 Mic Array…", "正在检测阵列…"],
    kernelNoUsbAudio: [
      "The current kernel lacks USB audio support. Flash the development boot.img and retry.",
      "当前内核缺少 USB audio 支持，请刷入研发 boot.img 后重试。",
    ],
    arrayBusy: [
      "The array is in use by another program (e.g. the system acoustics service). Stop it and retry.",
      "阵列正被其他程序占用（如系统声学服务），请停止占用后重试。",
    ],
    captureTimeout: [
      "Audio capture timed out. Retrying…",
      "采集超时，正在重试…",
    ],
    inputInterrupted: [
      "Audio interrupted. Check the USB connection and close other recorders. Retrying…",
      "音频输入中断，请检查 USB 连接并关闭其他录音程序。正在重试…",
    ],
    arrayMissing: [
      "16 Mic Array not found. Check the USB connection. Retrying…",
      "未找到 16 Mic Array，请检查 USB 连接。正在重试…",
    ],
    arrayFormat: [
      "The array must support 96 kHz, 16 channels and S32_LE. Check the firmware and USB speed. Retrying…",
      "阵列需支持 96 kHz、16 通道和 S32_LE，请检查固件和 USB 速率。正在重试…",
    ],
    arrayMultiple: [
      "Multiple arrays detected. Connect only one 16 Mic Array. Retrying…",
      "检测到多块匹配的 16 Mic Array，请仅连接一块。正在重试…",
    ],
  };
  const storageKey = "mic16.language";
  let language = "en";
  function text(key) {
    return messages[key][language === "zh-CN" ? 1 : 0];
  }
  // Keep the key on event-driven labels so a language change also refreshes
  // paused, offline and reconnecting views without opening another socket.
  function label(el, key, literal = "") {
    if (key) el.dataset.i18n = key;
    else delete el.dataset.i18n;
    el.textContent = key ? text(key) : literal;
  }
  function apply(lang) {
    language = lang === "zh-CN" ? lang : "en";
    document.documentElement.lang = language;
    for (const el of document.querySelectorAll("[data-lang]"))
      el.setAttribute("aria-pressed", String(el.dataset.lang === language));
    for (const el of document.querySelectorAll("[data-i18n]"))
      el.textContent = text(el.dataset.i18n);
    for (const el of document.querySelectorAll("[data-label]")) {
      const value = text(el.dataset.label);
      el.setAttribute("aria-label", value);
      if (el.hasAttribute("title")) el.title = value;
    }
  }
  function init(redraw) {
    let saved;
    try {
      saved = localStorage.getItem(storageKey);
    } catch {}
    apply(saved);
    for (const button of document.querySelectorAll("[data-lang]")) {
      button.onclick = () => {
        apply(button.dataset.lang);
        try {
          localStorage.setItem(storageKey, language);
        } catch {}
        redraw();
      };
    }
  }
  return { init, text, label };
})();
