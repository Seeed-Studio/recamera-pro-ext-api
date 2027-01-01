"""reCamera Pro 的取帧口：ffmpeg 子进程解 rkipc 的 H.265 子码流，吐 BGR 原始帧。

`core_inspection.video` 用 PyAV，相机上没有；设备的 OpenCV 也打不开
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
import os
import queue
import re
import select
import subprocess
import threading
import time
from urllib.parse import urlsplit

import numpy as np

from core_inspection.picture import FFMPEG_FROM_KEYFRAME, KEYFRAME_WAIT_S
from core_inspection.sources import redact_uri
from core_inspection.video import Picture, SourceError, starts_a_picture

LOG = logging.getLogger("inspection-assembly.rtsp")

#: rkipc 的子码流。`live/0` 是 4K 主码流；检测输入是 640x640，拉主码流纯属浪费
#: 解码时间。
DEFAULT_SUB_STREAM = "rtsp://127.0.0.1:5554/live/1"
DEFAULT_WIDTH = 640
DEFAULT_HEIGHT = 480

#: 外部摄像头探测 1 秒，不用默认的 5 秒：只影响首个画面的快慢。
#: 相机自己的码流保持默认：它的关键帧间隔是 10 秒，探测太短可能等不到解码参数。
EXTERNAL_INPUT = ["-analyzeduration", "1000000"]
#: 服务器发不出去时会丢掉积压的数据，走 TCP 也一样；相机自己的码流在应用读得太慢时也会丢。
#: 画面从此坏到下一个关键帧，解码器不报错。开了重排队列，ffmpeg 才会报告包序号有缺口，见
#: `log_errors`。不收声音：ffmpeg 报丢包时不分音频和视频，只丢了声音也会反复重连。
CHECK_PACKETS = ["-reorder_queue_size", "8", "-allowed_media_types", "video"]
#: H.264 解码器在关键帧之前什么都不交出来，所以分不清是没有视频还是没有关键帧。
NO_KEYFRAME = ("no keyframe in %g s, so there is no result. Set the keyframe interval of the "
               "camera to 1-2 s. A camera that never sends keyframes cannot be used. If its "
               "interval is short, no video arrives: check the network")

LOST_DATA = "the network lost video data"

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


#: 等着写进日志的 ffmpeg 报错。应用中心不读日志时写日志会卡住，不能因此挡住丢包检查，
#: 所以由另一个线程写；满了就丢掉。
LOG_LINES: queue.Queue[str] = queue.Queue(maxsize=200)


def write_log() -> None:
    while True:
        LOG.warning("ffmpeg: %s", LOG_LINES.get())
        LOG_LINES.task_done()


threading.Thread(target=write_log, name="ffmpeg-log", daemon=True).start()


def log_errors(stderr, lost: threading.Event) -> None:
    """把 ffmpeg 的报错交给 `write_log`，发现丢了数据时设置 `lost`。

    ffmpeg 会原样打出取帧地址，要先去掉密码。丢数据只有警告，没有别的接口；文字变了由
    `tests/test_lost_data.py` 发现，支持新固件时要用它的 ffmpeg 跑一遍。
    """
    old, previous = 0, b""
    with stderr:
        for line in stderr:
            # 一次缺 32768 个以上，或摄像头中途重新编号时，新的包全被当成迟到的旧包丢掉。
            # 偶尔一个是正常的。
            old += b"received too late" in line
            if b"RTP: missed" in line or old == 3:
                lost.set()
            if b"[warning]" not in line and line != previous and not LOG_LINES.full():
                LOG_LINES.put(redact_uri(line.decode("utf-8", "replace").rstrip()))
            previous = line


class FfmpegCapture:
    """一条 RTSP 连接，接口是 `core_inspection.sources.FrameSource` 要的 `read()` 和 `close()`。

    第一张一定是完整的关键帧。另有一条管道带出每帧在视频流里的时间，`DelayMeter` 据此发现
    画面晚到。时间从最早收到的数据算起。
    """

    def __init__(self, url: str = DEFAULT_SUB_STREAM,
                 width: int = DEFAULT_WIDTH, height: int = DEFAULT_HEIGHT,
                 transport: str = "tcp", fps: float = 0.0,
                 read_timeout_s: float = KEYFRAME_WAIT_S) -> None:
        self.url = url
        self.width = int(width)
        self.height = int(height)
        self.fps = float(fps or 0.0)
        self._read_timeout_s = float(read_timeout_s)
        self._frame_bytes = self.width * self.height * 3
        # `core_inspection.sources` 的节拍限速对 live 源不生效（它只给文件源补
        # sleep），所以 RTSP 这一路的限速必须在解码这一层做：ffmpeg 的滤镜
        # 直接少吐帧，进 NPU 的量与 CPU 上的拷贝量一起降下来。
        self._frames = 0
        self._first: Picture | None = None      # 打开时已经读出的第一帧
        self._cut_keyframe = False          # 接入时正好在第一个关键帧的中间
        self._keyframe_seen = threading.Event()
        self._lost = threading.Event()
        keyframe, keyframe_writer = os.pipe()
        self._times, writer = os.pipe()     # 每帧的时间
        self._unread = b""
        scale = "scale=%d:%d" % (self.width, self.height)
        cmd = [
            # repeat：相同的行不合并成「Last message repeated」，不然会漏掉丢包的警告。
            "ffmpeg", "-loglevel", "repeat+level+warning",
            "-rtsp_transport", transport,
            *([] if is_local_stream(url) else EXTERNAL_INPUT), *CHECK_PACKETS,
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
        threading.Thread(target=log_errors, args=(self._proc.stderr, self._lost),
                         name="ffmpeg-errors", daemon=True).start()
        threading.Thread(target=self._check_keyframe, args=(keyframe,),
                         name="ffmpeg-keyframe", daemon=True).start()
        os.close(writer)            # 只留给 ffmpeg，它退出时这边才读得到结尾
        LOG.info("ffmpeg capture started: %s -> %dx%d bgr24",
                 redact_uri(url), self.width, self.height)

    def _read_exact(self) -> bytes:
        """读满一整帧。管道 `read(n)` 只保证至多 n 字节，见模块 docstring。"""
        buf = bytearray()
        stdout = self._proc.stdout
        while len(buf) < self._frame_bytes:
            # 连接没断却一直不来数据时，ffmpeg 会永远等下去；报错让上层重连。
            deadline = time.monotonic() + self._read_timeout_s
            while not select.select([stdout], [], [], 0.2)[0]:
                if self._lost.is_set():
                    raise SourceError(LOST_DATA)
                if time.monotonic() > deadline:
                    raise SourceError(f"no video data for {self._read_timeout_s:g} s")
            chunk = stdout.read(self._frame_bytes - len(buf))
            if not chunk:
                raise SourceError("the stream ended; the app log has the details")
            buf += chunk
        return bytes(buf)

    def wait_first_frame(self) -> None:
        """等到第一帧，留给下一次 `read()`。等不到时说明原因。"""
        if not select.select([self._proc.stdout], [], [], self._read_timeout_s)[0]:
            raise SourceError(NO_KEYFRAME % self._read_timeout_s)
        try:
            first = self.read()
        except SourceError:
            raise SourceError(
                "the stream could not be opened, or it ended before the first keyframe; the app "
                "log has the details. If this stays, check the address and the login") from None
        # ffmpeg 先写原始数据，再写解码后的画面，所以这里一般不用等。
        if self._keyframe_seen.wait(1.0) and self._cut_keyframe:
            raise SourceError(
                "the connection began in the middle of a keyframe, connecting again. If this "
                "repeats, set the camera to H.264 Main or High profile")
        self._first = first

    def _check_keyframe(self, pipe: int) -> None:
        """看第一个关键帧的开头有没有缺。

        一帧分成多个切片时，接入可能正好落在关键帧中间。H.264 解码器少了前面的切片也照样
        当成关键帧，到下一个关键帧之前画面都是坏的，不报错。H.265 缺了它会丢掉整帧，
        不用查；按 H.264 看它的数据也认不出切片。
        """
        with open(pipe, "rb", buffering=0) as stream:
            head = stream.read(65536) + b"\0\0"        # 数据可能正好断在切片开头
            self._cut_keyframe = starts_a_picture(head, "h264") is False
            self._keyframe_seen.set()
            while stream.read(65536):           # 读到结束，管道写满会堵住 ffmpeg
                pass

    def read(self) -> Picture:
        if self._first is not None:
            first, self._first = self._first, None
            return first
        raw = self._read_exact()
        time_s = self._read_time()
        if self._lost.is_set():
            raise SourceError(LOST_DATA)
        frame = np.frombuffer(raw, dtype=np.uint8)
        return Picture(frame.reshape(self.height, self.width, 3), time_s)

    def _read_time(self) -> float | None:
        """这一帧的时间。ffmpeg 先写时间再写画面，所以读完画面时它已经在管道里。

        视频中途换分辨率或格式时，ffmpeg 会重建滤镜，帧号从 0 重新数。画面都缩放到同一
        尺寸，从画面上看不出来。帧号对不上就说明时间和画面不再一一对应，没法再判断画面
        晚了多少，所以整条连接重来。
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
        if found and int(found[1]) != self._frames:
            raise SourceError("the picture size or format changed")
        self._frames += 1
        return int(found[2]) / 1e6 if found and found[2] != b"NOPTS" else None

    def close(self) -> None:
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


class VideoFile:
    """本地视频文件，用 OpenCV 读。"""

    def __init__(self, uri: str) -> None:
        import cv2

        self._capture = cv2.VideoCapture(uri)
        if not self._capture.isOpened():
            raise SourceError("the video file cannot be opened")

    def read(self) -> Picture | None:
        ok, image = self._capture.read()
        return Picture(image) if ok else None

    def close(self) -> None:
        self._capture.release()


def capture_factory(spec):
    """`core_inspection.sources.FrameSource` 要的工厂。宽高取 `sources[]` 里的声明。

    只有 RTSP 走 ffmpeg 子进程。回放验收（拿一段已标注的素材喂这条常驻链路）用本地文件，
    设备的 OpenCV 打得开。
    """
    if not str(spec.uri).lower().startswith(("rtsp://", "rtsps://")):
        return VideoFile(spec.uri)

    capture = FfmpegCapture(spec.uri,
                            width=spec.width or DEFAULT_WIDTH,
                            height=spec.height or DEFAULT_HEIGHT,
                            fps=float(getattr(spec, "fps", 0) or 0))
    try:
        capture.wait_first_frame()
    except SourceError as exc:
        capture.close()
        message = f"{spec.stream_id}: {exc} ({redact_uri(spec.uri)})"
        LOG.warning("%s", message)
        raise SourceError(message) from None
    return capture
