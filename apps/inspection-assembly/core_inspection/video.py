"""取画面：摄像头 RTSP 流和视频文件走 PyAV（FFmpeg），USB 摄像头走 OpenCV。

各产品共用这一份。用法：反复调 `read()` 拿 `Picture`，返回 None 表示放完，出错抛
`SourceError`，用完调 `close()`。一个对象只在一个线程里用。

保证：给出的第一张是完整的关键帧，之后的画面不会引用没收到的画面；每张都是流里的真实尺寸，
中途变了也能从 `image.shape` 看出来。不保证：中途丢数据后的画面完整，H.264 不会报错。
"""
from __future__ import annotations

import time
from collections.abc import Iterator
from typing import NamedTuple

import numpy as np

from .picture import KEYFRAME_WAIT_S

OPEN_TIMEOUT_S = READ_TIMEOUT_S = 30.0
# 只影响首个画面的快慢：不测帧率，最多分析 1 秒。分析多久都不影响时间和关键帧的判断。
RTSP_OPTIONS = {"rtsp_transport": "tcp", "fpsprobesize": "0", "analyzeduration": "1000000"}


class SourceError(RuntimeError):
    """打不开，或者读不下去了。消息里不带地址，地址里可能有密码。"""


class Picture(NamedTuple):
    image: np.ndarray               # BGR，uint8
    time_s: float | None = None     # 视频里的时间，从最早收到的数据算起；不知道时为 None


def starts_a_picture(data: bytes, codec: str) -> bool | None:
    """这包数据的第一个切片是不是画面的开头；没有切片时返回 None。"""
    for unit in data.split(b"\0\0\1")[1:]:
        if codec == "h264" and unit[0] & 31 in (1, 5):
            return bool(unit[1] & 128)              # first_mb_in_slice 为 0
        if codec == "hevc" and (unit[0] >> 1) & 63 < 32:
            return bool(unit[2] & 128)              # first_slice_segment_in_pic_flag
    return None


class VideoReader:
    """一条 RTSP 连接或一个视频文件。RTSP 只用 TCP：UDP 丢包没有任何提示。"""

    def __init__(self, uri: str, live: bool) -> None:
        import av

        self._av = av
        av.logging.set_level(None)
        self._opened_at = time.monotonic()
        try:
            self._container = av.open(
                uri, options=RTSP_OPTIONS if live else {},
                timeout=(OPEN_TIMEOUT_S, READ_TIMEOUT_S) if live else None)
        except (av.FFmpegError, OSError) as exc:
            raise self._error(exc) from None
        if not self._container.streams.video:
            self._container.close()
            raise SourceError("there is no video in it")
        self._stream = self._container.streams.video[0]
        self._stream.thread_type = "SLICE"      # 按帧并行会多压几帧才输出
        self._live = live
        self._zero: int | None = None       # 最早的时间戳，给出第一个有时间的画面后不再变
        self._timed = False
        self._pictures = self._decode()

    def read(self) -> Picture | None:
        try:
            return next(self._pictures, None)
        except (self._av.FFmpegError, OSError) as exc:
            raise self._error(exc) from None

    def _error(self, exc: Exception) -> SourceError:
        if isinstance(exc, self._av.error.ExitError):       # 超时或对方断开，原文看不懂
            return SourceError("the connection was lost or timed out")
        return SourceError(getattr(exc, "strerror", None) or type(exc).__name__)

    def close(self) -> None:
        self._pictures.close()
        self._container.close()

    def _decode(self) -> Iterator[Picture]:
        started = joined = False
        for packet in self._container.demux(self._stream):
            if not self._timed and packet.pts is not None:
                self._zero = packet.pts if self._zero is None else min(self._zero, packet.pts)
            if self._live:
                # 一包是一帧。少了开头的切片，解码器照样当成完整画面，缺的部分用别的内容
                # 补上，之后的画面也全是坏的，没有任何标志。
                whole = starts_a_picture(bytes(packet), self._stream.codec_context.name)
                if whole is False:
                    if not joined:
                        continue            # 接入时正好在一帧中间
                    raise SourceError("the start of a picture is missing or its slices are out "
                                      "of order. If this repeats, set the camera to H.264 Main "
                                      "or High profile")
                joined = joined or whole is True
            try:
                frames = packet.decode()
            except self._av.InvalidDataError:
                continue            # 这一包坏了，后面的还能解
            for frame in frames:
                started = started or frame.key_frame
                if started:
                    yield self._picture(frame)
            if self._live and not started \
                    and time.monotonic() - self._opened_at > KEYFRAME_WAIT_S:
                break
        if not started:
            waited = f" within {KEYFRAME_WAIT_S:.0f} s" if self._live else ""
            raise SourceError(f"the video has no keyframe{waited}. Set the camera's keyframe "
                              "interval to 1-2 s and turn off smart coding or intra refresh")

    def _picture(self, frame) -> Picture:
        # 色彩按 BT.601 换算，与以前用 OpenCV 时一致，模型看到的颜色不变。
        image = frame.reformat(format="bgr24", src_colorspace="ITU601",
                               interpolation="BICUBIC").to_ndarray()
        if frame.rotation:
            image = np.ascontiguousarray(np.rot90(image, frame.rotation // 90))
        if frame.pts is None:
            # RTSP 的第一个数据包没有时间戳。它是最早收到的，时间就是 0。
            return Picture(image, None if self._timed else 0.0)
        self._timed = True
        return Picture(image, float((frame.pts - self._zero) * self._stream.time_base))


class UsbCamera:
    """USB 摄像头（V4L2）。每一帧都是完整画面，没有关键帧和网络延迟的问题。"""

    MAX_FAILURES = 30

    def __init__(self, uri: str, width: int | None = None, height: int | None = None,
                 fps: float | None = None) -> None:
        import cv2

        self._capture = cv2.VideoCapture(int(uri.rsplit("video", 1)[-1]), cv2.CAP_V4L2)
        if not self._capture.isOpened():
            raise SourceError("cannot open the USB camera")
        for prop, value in ((cv2.CAP_PROP_FRAME_WIDTH, width),
                            (cv2.CAP_PROP_FRAME_HEIGHT, height), (cv2.CAP_PROP_FPS, fps),
                            (cv2.CAP_PROP_BUFFERSIZE, 1)):
            if value:
                self._capture.set(prop, value)

    def read(self) -> Picture:
        for _ in range(self.MAX_FAILURES):
            ok, image = self._capture.read()
            if ok:
                return Picture(image)
            time.sleep(0.05)
        raise SourceError(f"{self.MAX_FAILURES} consecutive read failures")

    def close(self) -> None:
        self._capture.release()
