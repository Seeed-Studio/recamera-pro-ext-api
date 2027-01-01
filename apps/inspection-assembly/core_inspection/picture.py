"""一帧画面能不能拿来判定。与 edge-inspection-surface 和 reCamera Pro 应用共用一份。

模型在灰屏、黑屏上找不到缺陷，「没检出」就会被当成合格。这里拦两种画面：

1. 刚连上、还没等到关键帧的画面。H.265 解码器缺少参考帧时会交出灰屏，不报错。
2. 明显无效的画面：几乎没有明暗变化，或者几乎整幅是同一个亮度。

拦不住的：中途丢包造成的局部花屏、模糊、没对准。解码器不会把这些告诉程序。
"""
from __future__ import annotations

import numpy as np

KEYFRAME_WAIT_S = 30.0
# 用 DeepPCB、NEU-DET、DAGM 和 H.265 灰屏定的，见 docs/IMPL-NOTES.md。
MIN_CONTRAST = 5.0          # 灰度标准差，0-255
MAX_ONE_LEVEL = 0.97        # 同一亮度（±3）的像素占比
LARGE_PIXELS = 1920 * 1088

# 用 ffmpeg 命令行取流时，放在 -vf 最前面，效果同 KeyframeGate。
FFMPEG_FROM_KEYFRAME = "select='gt(selected_n,0)+key'"


class KeyframeGate:
    """每条连接新建一个：等到第一个关键帧才放行。

    不能看画面类型是不是 I：普通 I 帧之后的画面仍可以引用更早、没有收到的画面，只有
    关键帧之后的不会。OpenCV 不给逐帧的关键帧标志，只能问「最近读到的数据包是不是
    关键帧」（`CAP_PROP_LRF_HAS_KEY_FRAME`）。解码器会压着几帧才输出，所以看到关键帧的
    数据包后再丢 `HOLD_FRAMES` 帧。前提是单线程解码（`CAP_PROP_N_THREADS` 为 1）：
    多线程会多压几帧。取不到标志时不放行。
    """

    HOLD_FRAMES = 4         # B 帧重排最多压的帧数，常见编码器是 2-3

    def __init__(self, opened_at: float, limit_s: float = KEYFRAME_WAIT_S) -> None:
        self._opened_at = opened_at
        self._limit_s = limit_s
        self._hold: int | None = None       # None = 还没看到关键帧
        self.passed = False
        self.expired = False

    def admit(self, now: float, packet_is_key: bool) -> bool:
        if self.passed:
            return True
        if self._hold is not None:
            self._hold -= 1
        elif packet_is_key:
            self._hold = self.HOLD_FRAMES
        self.passed = self._hold == 0
        self.expired = self._hold is None and now - self._opened_at > self._limit_s
        return self.passed

    @property
    def message(self) -> str:
        if not self.expired:
            return "waiting for the first keyframe"
        return (f"the camera sent no keyframe within {self._limit_s:.0f} s. Set its keyframe "
                "interval to 1-2 s and turn off smart coding or intra refresh")


def _area_mean(a: np.ndarray, n: int) -> np.ndarray:
    """沿第 0 轴按面积平均缩到 n 格，跨格的行按比例分摊，等同 OpenCV 的 INTER_AREA。"""
    size = a.shape[0]
    if size <= n:
        return a.astype(np.float32)
    edges = np.arange(n + 1) * size / n
    whole = edges.astype(int)
    start, rows = whole[:-1], np.diff(whole)
    # 每格先累加整行。uint8 用 uint16 累加，257 行以内不会溢出；写进同一块内存，
    # 1080p 比直接取行再转浮点快约 4 倍。
    total = np.zeros((n, *a.shape[1:]),
                     np.uint16 if a.dtype == np.uint8 and rows.max() <= 257 else np.float32)
    row = np.empty(total.shape, a.dtype)
    for k in range(rows.min()):
        total += np.take(a, start + k, axis=0, out=row, mode="clip")
    for k in range(rows.min(), rows.max()):
        total[rows > k] += a[start[rows > k] + k]
    total = total.astype(np.float32)
    part = (edges - whole).astype(np.float32).reshape(-1, *[1] * (a.ndim - 1))
    if part.any():
        part = part * a[np.minimum(whole, size - 1)]
        total += part[1:]
        total -= part[:-1]
    total *= n / size
    return total


def unusable(frame: np.ndarray, min_contrast: float = MIN_CONTRAST,
             max_one_level: float = MAX_ONE_LEVEL) -> str:
    """画面明显无效时返回原因（英文），可以判定时返回空串。

    `frame` 是 BGR；RGB 画面传 `frame[..., ::-1]`。只用 numpy，各产品不必都装 OpenCV。
    """
    columns = np.ascontiguousarray(_area_mean(np.ascontiguousarray(frame), 120).swapaxes(0, 1))
    small = _area_mean(columns, 160)
    grey = np.rint(small @ np.array([0.114, 0.587, 0.299], np.float32)).astype(np.uint8)
    contrast = float(grey.std())
    if contrast < min_contrast:
        return f"picture unusable: contrast {contrast:.1f} is below {min_contrast:g}"
    levels = np.bincount(grey.ravel(), minlength=256)
    one_level = float(np.convolve(levels, np.ones(7), "same").max() / grey.size)
    if one_level > max_one_level:
        return (f"picture unusable: {one_level:.0%} of it has the same brightness, "
                f"limit {max_one_level:.0%}")
    return ""
