"""reCamera Pro 的取帧口：ffmpeg 子进程解 rkipc 的 H.265 子码流，吐 BGR 原始帧。

`core_inspection.sources.open_capture` 用 `cv2.VideoCapture`，在这块板上打不开
RTSP：设备自带的 OpenCV 4.6.0 没有 ffmpeg 后端，`isOpened()` 直接 False。这里换掉
的只是「怎么拿到一帧 BGR」，`FrameSource` 的线程模型、丢帧策略、失败重试全部沿用
core——`InspectionApp(capture_factory=...)` 就是给这种平台差异留的口子。

**为什么不是 go2rtc 的 `/api/frame.jpeg`。** 那个端点每次请求都现做一次
H.265→JPEG 转码，同一台设备实测单次 4.9-10.0 s，接进常驻链路是 0.1 fps。抓一张
图排查它够用，做常驻取帧不行。

**读管道必须读满一整帧。** `subprocess` 的管道 `read(n)` 只保证「至多 n 字节」，
一帧 640x480x3 = 921 600 字节远超一次管道读的量。按「少于 n 就当流结束」写，表现
是一帧都收不到且没有任何报错。

**取帧不停自带应用。** 这路 RTSP 的来源正是 rkipc；appmgr 的单活切换只关别的推理
应用，不关供帧链路。
"""
from __future__ import annotations

import logging
import math
import os
import re
import select
import subprocess
from urllib.parse import urlsplit

import numpy as np

from core_inspection.sources import SourceError, open_capture, redact_uri

LOG = logging.getLogger("inspection-assembly.rtsp")

#: rkipc 的子码流。`live/0` 是 4K 主码流；检测输入是 640x640，拉主码流纯属浪费
#: 解码时间。
DEFAULT_SUB_STREAM = "rtsp://127.0.0.1:5554/live/1"
DEFAULT_WIDTH = 640
DEFAULT_HEIGHT = 480


#: 打开外部摄像头时的参数。探测 1 秒，不用默认的 5 秒，理由见
#: `core_inspection.sources.FFMPEG_OPTIONS`。不用按帧并行解码：它每多一个线程就压住
#: 一帧，4 帧/秒的摄像头会因此晚 1 秒以上，从时间戳上看不出来。
TIMED_INPUT = ["-analyzeduration", "1000000", "-thread_type", "slice"]
#: 比常见的最长关键帧间隔（20 秒左右）长，比读帧的超时（30 秒）短。
NO_KEYFRAME_S = 25


def is_local_stream(url: str) -> bool:
    """相机自己的码流不经过网络，没有延迟可查。"""
    return urlsplit(url.strip()).hostname in ("127.0.0.1", "localhost", "::1")


def timed_filters(fps: float, scale: str, writer: int) -> str:
    """把每帧时间（微秒）写进管道 `writer` 的滤镜。

    从第一个关键帧开始：连上时多半在两个关键帧之间，H.265 解码器会先吐出缺参考帧的
    花屏画面。没有关键帧的码流（逐行刷新）等 `NO_KEYFRAME_S` 秒后照常放行。

    限速用 `select` 只丢帧。`fps` 滤镜会给低帧率的摄像头补重复画面，还要等下一帧到了
    才放出这一帧。
    """
    steps = ["settb=1/1000000",
             f"select='gt(selected_n\\,0)+key+gt(t\\,{NO_KEYFRAME_S})'"]
    if fps > 0:
        slot = f"floor({{}}*{fps:g}+0.001)"
        steps.append("select='isnan(prev_t)+gt(%s\\,%s)'"
                     % (slot.format("t"), slot.format("prev_t")))
    steps += [scale, "metadata=mode=add:key=k:value=1",
              f"metadata=mode=print:direct=1:file=pipe\\\\:{writer}"]
    return ",".join(steps)


class FfmpegCapture:
    """`cv2.VideoCapture` 接口的一个子集，够 `core_inspection.sources.FrameSource` 用。

    `timestamps=True` 时另开一条管道，每帧带出它在视频流里的时间，`get(0)` 返回它，
    `DelayMeter` 据此发现画面晚到。时间从最早收到的数据算起，与 OpenCV 相同。
    """

    def __init__(self, url: str = DEFAULT_SUB_STREAM,
                 width: int = DEFAULT_WIDTH, height: int = DEFAULT_HEIGHT,
                 transport: str = "tcp", fps: float = 0.0,
                 read_timeout_s: float = 30.0, timestamps: bool = False) -> None:
        self.url = url
        self.width = int(width)
        self.height = int(height)
        self.fps = float(fps or 0.0)
        self._read_timeout_s = float(read_timeout_s)
        self._frame_bytes = self.width * self.height * 3
        # `core_inspection.sources` 的节拍限速对 live 源不生效（它只给文件源补
        # sleep），所以 RTSP 这一路的限速必须在解码这一层做：ffmpeg 的 fps 滤镜
        # 直接少吐帧，进 NPU 的量与 CPU 上的拷贝量一起降下来。
        scale = "scale=%d:%d" % (self.width, self.height)
        timing, vf, sync, pipes = [], scale, [], {}
        self._frame_ms = math.nan
        self._frames = 0
        self._times = None          # 时间管道的读端
        self._unread = b""
        if timestamps:
            self._times, writer = os.pipe()
            timing, sync, pipes = TIMED_INPUT, ["-vsync", "passthrough"], {"pass_fds": (writer,)}
            vf = timed_filters(self.fps, scale, writer)
        elif self.fps > 0:
            vf = "fps=%g,%s" % (self.fps, scale)
        cmd = [
            "ffmpeg", "-loglevel", "error",
            "-rtsp_transport", transport, *timing,
            "-i", url,
            "-an",
            "-vf", vf, *sync,
            "-f", "rawvideo", "-pix_fmt", "bgr24", "-",
        ]
        # 直接继承 supervisor 的 stderr，ffmpeg 的启动/解码错误才能进入 app.log；
        # 不使用 PIPE，避免无人 drain 时把子进程堵死。
        self._proc = subprocess.Popen(
            cmd, stdout=subprocess.PIPE, stderr=None,
            bufsize=0, **pipes)
        if timestamps:
            os.close(writer)      # 只留给 ffmpeg，它退出时这边才读得到结尾
        LOG.info("ffmpeg capture started: %s -> %dx%d bgr24",
                 redact_uri(url), self.width, self.height)

    def isOpened(self) -> bool:  # noqa: N802 - cv2.VideoCapture 的接口名
        return self._proc is not None and self._proc.poll() is None

    def set(self, *_args) -> bool:  # noqa: A003 - 尺寸由构造时的 scale 决定
        return False

    def _read_exact(self):
        """读满一整帧。管道 `read(n)` 只保证至多 n 字节，见模块 docstring。"""
        buf = bytearray()
        stdout = self._proc.stdout
        while len(buf) < self._frame_bytes:
            # 连接没断却一直不来数据时，ffmpeg 会永远等下去；结束它，让上层重连。
            if not select.select([stdout], [], [], self._read_timeout_s)[0]:
                LOG.warning("no video data for %gs, restarting ffmpeg",
                            self._read_timeout_s)
                self._proc.kill()
                return None
            chunk = stdout.read(self._frame_bytes - len(buf))
            if not chunk:
                return None
            buf += chunk
        return buf

    def read(self):
        if self._proc is None:
            return False, None
        try:
            raw = self._read_exact()
        except (OSError, ValueError):
            return False, None
        if raw is None:
            return False, None
        if self._times is not None:
            self._read_time()
        frame = np.frombuffer(bytes(raw), dtype=np.uint8)
        return True, frame.reshape(self.height, self.width, 3)

    def _read_time(self) -> None:
        """这一帧的时间。ffmpeg 先写时间再写画面，所以读完画面时它已经在管道里。"""
        # 每帧两行，第二行是附带的 metadata。几帧的时间可能一起到，多读的留给下一帧。
        while (self._unread.count(b"\n") < 2
               and select.select([self._times], [], [], 1.0)[0]):
            chunk = os.read(self._times, 4096)
            if not chunk:
                break
            self._unread += chunk
        line, _, self._unread = (self._unread.split(b"\n", 2) + [b"", b""])[:3]
        found = re.match(rb"frame:(\d+) +pts:(-?\d+) ", line)
        if found and int(found[1]) == self._frames:
            self._frame_ms = int(found[2]) / 1000.0
        else:
            self._frame_ms = math.nan
        self._frames += 1

    def get(self, prop: int) -> float:
        """只支持 `CAP_PROP_POS_MSEC`（0）；没有时间戳时是 NaN。"""
        return self._frame_ms if prop == 0 else 0.0

    def release(self) -> None:
        if self._times is not None:
            os.close(self._times)
            self._times = None
        proc, self._proc = self._proc, None
        if proc is None:
            return
        try:
            proc.kill()
            proc.wait(timeout=5)
        except Exception:  # noqa: BLE001 - 收尾失败不影响退出码
            pass
        finally:
            if proc.stdout is not None:
                try:
                    proc.stdout.close()
                except OSError:
                    pass


def capture_factory(spec):
    """`core_inspection.sources.FrameSource` 要的工厂。宽高取 `sources[]` 里的声明。

    只有 RTSP 走 ffmpeg 子进程。指向本地文件时交回 core 的 `open_capture`：设备的
    OpenCV 打不开 RTSP，但打得开本地视频文件，而回放验收（拿一段已标注的素材喂
    这条常驻链路）需要的正是后者。
    """
    if not str(spec.uri).lower().startswith(("rtsp://", "rtsps://")):
        return open_capture(spec)

    capture = FfmpegCapture(spec.uri,
                            width=spec.width or DEFAULT_WIDTH,
                            height=spec.height or DEFAULT_HEIGHT,
                            fps=float(getattr(spec, "fps", 0) or 0),
                            timestamps=spec.delay_check)
    if not capture.isOpened():
        capture.release()
        raise SourceError("cannot open source %s: %s (ffmpeg exited immediately)"
                          % (spec.stream_id, redact_uri(spec.uri)))
    return capture
