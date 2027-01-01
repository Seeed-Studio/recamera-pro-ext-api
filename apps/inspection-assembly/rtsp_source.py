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
import threading
from urllib.parse import urlsplit

import numpy as np

from core_inspection.picture import FFMPEG_FROM_KEYFRAME, KEYFRAME_WAIT_S
from core_inspection.sources import PACKET_IS_KEY, POS_MSEC, SourceError, open_capture, redact_uri

LOG = logging.getLogger("inspection-assembly.rtsp")

#: rkipc 的子码流。`live/0` 是 4K 主码流；检测输入是 640x640，拉主码流纯属浪费
#: 解码时间。
DEFAULT_SUB_STREAM = "rtsp://127.0.0.1:5554/live/1"
DEFAULT_WIDTH = 640
DEFAULT_HEIGHT = 480

#: 外部摄像头探测 1 秒，不用默认的 5 秒，理由见 `core_inspection.sources.FFMPEG_OPTIONS`。
#: 相机自己的码流保持默认：它的关键帧间隔是 10 秒，探测太短可能等不到解码参数。
EXTERNAL_INPUT = ["-analyzeduration", "1000000"]
#: H.264 解码器在关键帧之前什么都不交出来，所以分不清是没有视频还是没有关键帧。
NO_KEYFRAME = ("no keyframe in %g s, so there is no result. Set the keyframe interval of the "
               "camera to 1-2 s. A camera that never sends keyframes cannot be used. If its "
               "interval is short, no video arrives: check the network")


def is_local_stream(url: str) -> bool:
    return urlsplit(url.strip()).hostname in ("127.0.0.1", "localhost", "::1")


def filters(fps: float, scale: str, writer: int) -> str:
    """从第一个关键帧开始、限速、并把每帧时间（微秒）写进管道 `writer` 的滤镜。

    连上时多半在两个关键帧之间。H.265 解码器这时缺参考帧，照样交出灰屏或花屏，不报错；
    模型在上面找不到缺陷，就会判成合格。所以第一个关键帧之前的画面一张都不放出去，等
    不到也不放。每次重连都是新的 ffmpeg，同样从头等起。

    限速用 `select` 只丢帧。`fps` 滤镜会给低帧率的码流补重复画面，还要等下一帧到了才
    放出这一帧。
    """
    steps = [FFMPEG_FROM_KEYFRAME, "settb=1/1000000"]
    if fps > 0:
        slot = f"floor({{}}*{fps:g}+0.001)"
        steps.append("select='isnan(prev_t)+gt(%s\\,%s)'"
                     % (slot.format("t"), slot.format("prev_t")))
    steps += [scale, "metadata=mode=add:key=k:value=1",
              f"metadata=mode=print:direct=1:file=pipe\\\\:{writer}"]
    return ",".join(steps)


def starts_a_picture(data: bytes, codec: str) -> bool | None:
    """这包数据的第一个切片是不是画面的开头；没有切片时返回 None。

    与 edge-inspection-assembly 的 `core_inspection.video` 同名同义，那份定稿后改为引用它。
    """
    for unit in data.split(b"\0\0\1")[1:]:
        if codec == "h264" and unit[0] & 31 in (1, 5):
            return bool(unit[1] & 128)              # first_mb_in_slice 为 0
    return None


def log_errors(stderr) -> None:
    """把 ffmpeg 的报错写进应用日志。它会原样打出取帧地址，要先去掉密码。"""
    with stderr:
        for line in stderr:
            LOG.warning("ffmpeg: %s", redact_uri(line.decode("utf-8", "replace").rstrip()))


class FfmpegCapture:
    """`cv2.VideoCapture` 接口的一个子集，够 `core_inspection.sources.FrameSource` 用。

    另有一条管道带出每帧在视频流里的时间，`get(0)` 返回它，`DelayMeter` 据此发现画面
    晚到。时间从最早收到的数据算起，与 OpenCV 相同。
    """

    def __init__(self, url: str = DEFAULT_SUB_STREAM,
                 width: int = DEFAULT_WIDTH, height: int = DEFAULT_HEIGHT,
                 transport: str = "tcp", fps: float = 0.0,
                 read_timeout_s: float = KEYFRAME_WAIT_S) -> None:
        self.url = url
        self.width = int(width)
        self.height = int(height)
        self.fps = float(fps or 0.0)
        self.read_timeout_s = float(read_timeout_s)
        self._frame_bytes = self.width * self.height * 3
        # `core_inspection.sources` 的节拍限速对 live 源不生效（它只给文件源补
        # sleep），所以 RTSP 这一路的限速必须在解码这一层做：ffmpeg 的滤镜
        # 直接少吐帧，进 NPU 的量与 CPU 上的拷贝量一起降下来。
        self._frame_ms = math.nan
        self._frames = 0
        self._first = None          # 打开时已经读出的第一帧
        self.timed_out = False
        self.cut_keyframe = False           # 接入时正好在第一个关键帧的中间
        self._keyframe_seen = threading.Event()
        keyframe, keyframe_writer = os.pipe()
        self._stream_changed = False
        self._times, writer = os.pipe()     # 每帧的时间
        self._unread = b""
        scale = "scale=%d:%d" % (self.width, self.height)
        cmd = [
            "ffmpeg", "-loglevel", "error",
            "-rtsp_transport", transport,
            *([] if is_local_stream(url) else EXTERNAL_INPUT),
            # 不用按帧并行解码：它每多一个线程就压住一帧，4 帧/秒的摄像头会因此晚 1 秒
            # 以上，从时间戳上看不出来。
            "-thread_type", "slice",
            "-i", url,
            "-an",
            "-vf", filters(self.fps, scale, writer), "-vsync", "passthrough",
            "-f", "rawvideo", "-pix_fmt", "bgr24", "-",
            # 第一个关键帧不解码，原样再给一份，只给这一包，见 `_check_keyframe`。
            "-map", "0:v:0", "-c", "copy", "-frames:v", "1", "-flush_packets", "1",
            "-f", "data", f"pipe:{keyframe_writer}",
        ]
        self._proc = subprocess.Popen(
            cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
            bufsize=0, pass_fds=(writer, keyframe_writer))
        os.close(keyframe_writer)
        # 一直读到 ffmpeg 退出：没人读的管道写满后会把它堵死。
        threading.Thread(target=log_errors, args=(self._proc.stderr,),
                         name="ffmpeg-errors", daemon=True).start()
        threading.Thread(target=self._check_keyframe, args=(keyframe,),
                         name="ffmpeg-keyframe", daemon=True).start()
        os.close(writer)            # 只留给 ffmpeg，它退出时这边才读得到结尾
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
            if not select.select([stdout], [], [], self.read_timeout_s)[0]:
                LOG.warning("no video data for %gs, restarting ffmpeg",
                            self.read_timeout_s)
                self.timed_out = True
                self._proc.kill()
                return None
            chunk = stdout.read(self._frame_bytes - len(buf))
            if not chunk:
                return None
            buf += chunk
        return buf

    def wait_first_frame(self) -> bool:
        """等到第一帧（一定是关键帧）。它留给下一次 `read()`。"""
        self._first = self.read()
        # ffmpeg 先写原始数据，再写解码后的画面，所以这里一般不用等。
        return self._first[0] and not (self._keyframe_seen.wait(1.0) and self.cut_keyframe)

    def _check_keyframe(self, pipe: int) -> None:
        """看第一个关键帧的开头有没有缺。

        一帧分成多个切片时，接入可能正好落在关键帧中间。H.264 解码器少了前面的切片也照样
        当成关键帧，到下一个关键帧之前画面都是坏的，不报错。H.265 缺了它会丢掉整帧，
        不用查；按 H.264 看它的数据也认不出切片。
        """
        with open(pipe, "rb", buffering=0) as stream:
            head = stream.read(65536) + b"\0\0"        # 数据可能正好断在切片开头
            self.cut_keyframe = starts_a_picture(head, "h264") is False
            self._keyframe_seen.set()
            while stream.read(65536):           # 读到结束，管道写满会堵住 ffmpeg
                pass

    def read(self):
        if self._first is not None:
            first, self._first = self._first, None
            return first
        if self._proc is None or self._stream_changed:
            return False, None
        try:
            raw = self._read_exact()
        except (OSError, ValueError):
            return False, None
        if raw is None:
            return False, None
        self._read_time()
        if self._stream_changed:
            LOG.warning("the picture size or format of %s changed, connecting again",
                        redact_uri(self.url))
            self._proc.kill()
            return False, None
        frame = np.frombuffer(bytes(raw), dtype=np.uint8)
        return True, frame.reshape(self.height, self.width, 3)

    def _read_time(self) -> None:
        """这一帧的时间。ffmpeg 先写时间再写画面，所以读完画面时它已经在管道里。

        视频中途换分辨率或格式时，ffmpeg 会重建滤镜，帧号从 0 重新数。帧号对不上就说明
        时间和画面不再一一对应，没法再判断画面晚了多少，所以整条连接重来。
        """
        # 每帧两行，第二行是附带的 metadata。几帧的时间可能一起到，多读的留给下一帧。
        while (self._unread.count(b"\n") < 2
               and select.select([self._times], [], [], 1.0)[0]):
            chunk = os.read(self._times, 4096)
            if not chunk:
                break
            self._unread += chunk
        line, _, self._unread = (self._unread.split(b"\n", 2) + [b"", b""])[:3]
        found = re.match(rb"frame:(\d+) +pts:(-?\d+|NOPTS) ", line)
        self._stream_changed = bool(found) and int(found[1]) != self._frames
        has_time = bool(found) and found[2] != b"NOPTS"
        self._frame_ms = int(found[2]) / 1000.0 if has_time else math.nan
        self._frames += 1

    def get(self, prop: int) -> float:
        """`FrameSource` 要用的两个属性。没有时间戳时，时间是 NaN。

        第一个关键帧之前的画面 ffmpeg 都不放出来，所以总是报「是关键帧」。
        `KeyframeGate` 随后仍会丢掉每次连上后的头 4 帧。
        """
        return {POS_MSEC: self._frame_ms, PACKET_IS_KEY: 1.0}.get(prop, 0.0)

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
                            fps=float(getattr(spec, "fps", 0) or 0))
    if capture.wait_first_frame():
        return capture
    capture.release()
    if capture.cut_keyframe:
        reason = ("the connection began in the middle of a keyframe, connecting again. If this "
                  "repeats, set the camera to H.264 Main or High profile")
    elif capture.timed_out:
        reason = NO_KEYFRAME % capture.read_timeout_s
    else:
        reason = ("the stream could not be opened, or it ended before the first keyframe; "
                  "the app log has the details. If this stays, check the address and the login")
    message = "%s: %s (%s)" % (spec.stream_id, reason, redact_uri(spec.uri))
    LOG.warning("%s", message)
    raise SourceError(message)
