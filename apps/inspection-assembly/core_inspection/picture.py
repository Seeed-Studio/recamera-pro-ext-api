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
FFMPEG_FROM_KEYFRAME = "select='if(eq(pict_type,I),st(0,1));ld(0)'"


class KeyframeGate:
    """每条连接新建一个：等到第一个关键帧才放行。

    `frame_type` 是 OpenCV 的 `CAP_PROP_FRAME_TYPE`，即 'I' / 'P' / 'B' 的字符码。
    取不到类型时不放行：分不清是不是灰屏，就不能当成正常画面。
    """

    def __init__(self, opened_at: float, limit_s: float = KEYFRAME_WAIT_S) -> None:
        self._opened_at = opened_at
        self._limit_s = limit_s
        self._types_seen = False
        self.passed = False
        self.expired = False

    def admit(self, now: float, frame_type: float | None) -> bool:
        if not self.passed:
            code = int(frame_type or 0)
            self._types_seen = self._types_seen or code in (ord("P"), ord("B"))
            self.passed = code == ord("I")
            self.expired = not self.passed and now - self._opened_at > self._limit_s
        return self.passed

    @property
    def message(self) -> str:
        if not self.expired:
            return "waiting for the first keyframe"
        if not self._types_seen:
            return ("cannot tell keyframes apart on this stream, so its pictures cannot be "
                    "trusted. Set the camera to H.264")
        return (f"the camera sent no keyframe within {self._limit_s:.0f} s. Set its keyframe "
                "interval to 1-2 s and turn off smart coding or intra refresh")


def unusable(frame: np.ndarray, min_contrast: float = MIN_CONTRAST,
             max_one_level: float = MAX_ONE_LEVEL) -> str:
    """画面明显无效时返回原因（英文），可以判定时返回空串。"""
    import cv2

    grey = cv2.resize(cv2.cvtColor(frame, cv2.COLOR_BGR2GRAY), (160, 120),
                      interpolation=cv2.INTER_AREA)
    contrast = float(grey.std())
    if contrast < min_contrast:
        return f"picture unusable: contrast {contrast:.1f} is below {min_contrast:g}"
    levels = np.bincount(grey.ravel(), minlength=256)
    one_level = float(np.convolve(levels, np.ones(7), "same").max() / grey.size)
    if one_level > max_one_level:
        return (f"picture unusable: {one_level:.0%} of it has the same brightness, "
                f"limit {max_one_level:.0%}")
    return ""
