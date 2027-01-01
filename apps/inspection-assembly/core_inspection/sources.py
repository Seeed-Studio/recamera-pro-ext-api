"""视频源采集。RTSP / USB / 视频文件，每路一个独占采集线程。

spec §5「单线程独占采集」：打开、读、关都在采集线程里，
其它线程一律通过 `read()` 拿已解码好的帧。

实时源（rtsp/usb）只保留最新帧，堆积就丢，保证判定跟得上产线；
文件源不丢帧（评测要可复现），采集线程在下游没取走时阻塞。
"""
from __future__ import annotations

import logging
import math
import queue
import random
import re
import threading
import time
from dataclasses import dataclass
from typing import Any

import numpy as np

from .checks import reject_url_as_file, stale_frame_s
from .config import infer_kind
from .picture import LARGE_PIXELS
from .types import FrameMeta
from .video import SourceError, UsbCamera, VideoReader

LOGGER = logging.getLogger(__name__)

LIVE_KINDS = ("rtsp", "usb")

def redact_uri(text: str) -> str:
    """去掉 `scheme://用户:密码@` 里的凭据。/healthz 与面板没有登录，不能带出密码。"""
    return re.sub(r"(\w+://)\S*@", r"\1***@", text)


@dataclass(frozen=True)
class SourceSpec:
    """config 里的一条 `sources[]`。"""

    stream_id: str
    uri: str
    kind: str
    width: int | None = None
    height: int | None = None
    fps: float | None = None
    loop: bool = False
    delay_check: bool = True     # 摄像头时间戳快慢不准时才关

    @classmethod
    def from_config(cls, entry: dict[str, Any]) -> "SourceSpec":
        uri = str(entry["uri"])
        stream_id = str(entry["stream_id"])
        kind = str(entry.get("kind") or infer_kind(uri))
        reject_url_as_file(stream_id, uri, kind)
        return cls(
            stream_id=stream_id,
            uri=uri,
            kind=kind,
            width=entry.get("width"),
            height=entry.get("height"),
            fps=entry.get("fps"),
            loop=bool(entry.get("loop", False)),
            delay_check=bool(entry.get("delay_check", True)),
        )

    @property
    def is_live(self) -> bool:
        return self.kind in LIVE_KINDS


def open_capture(spec: SourceSpec) -> VideoReader | UsbCamera:
    try:
        if spec.kind == "usb":
            return UsbCamera(spec.uri, spec.width, spec.height, spec.fps)
        return VideoReader(spec.uri, live=spec.kind == "rtsp")
    except SourceError as exc:
        raise SourceError(f"cannot open source {spec.stream_id} "
                          f"({redact_uri(spec.uri)}): {exc}") from None


class DelayMeter:
    """估计一条 RTSP 连接里的画面晚到了多少秒。每条连接新建一个。

    网络变慢或卡住时，画面在途中越积越多，读出来却像是刚拍的。视频时间戳不受影响：
    `到达时刻 - 视频时间` 比没有积压时大多少，画面就晚了多少。

    刚连上时不知道「没有积压」是多少，先按「最早收到的数据在开始连接的那一刻拍下」算，
    宁可高估。视频时间从最早收到的数据算起，等关键帧的那段时间也算在内，不会当成延迟。
    相邻两段 `SETTLE_S` 秒里差值的最小值不再变化，而且估计的延迟不超过 `settle_limit_s`，
    才认为积压已经放完，再以它为准。带宽刚好等于码率时积压不增不减，只看「不再变化」
    会把十几秒的积压当成没有延迟。取最小值是因为网络抖动只会让画面晚到，不会早到。
    看不到的是摄像头编码等固定延迟，所以调用方的上限要留余量。
    """

    SETTLE_S = 2.0
    SETTLE_TOLERANCE_S = 0.1
    CLOCK_DRIFT = 0.005      # 摄像头时钟允许偏慢 0.5%；比这更慢的积压看不出来
    JUMP_S = 1.0
    STUCK_FRAMES = 3

    def __init__(self, opened_at: float, settle_limit_s: float) -> None:
        self._opened_at = opened_at
        self._settle_limit_s = settle_limit_s
        self._base: float | None = None
        self._arrival = self._pts = 0.0
        self._window = (0.0, math.inf)          # 这一段的起点、差值最小值
        self._last_low = math.inf               # 上一段的差值最小值
        self._settled = False
        self._stuck = 0
        self.delay = 0.0
        self.usable: bool | None = None      # None = 还没看到第二帧

    def update(self, arrival: float, pts: float | None) -> float | None:
        """返回这一帧晚了多少秒；时间戳不可用时返回 None。"""
        if self.usable is False:
            return None
        if self._base is None and pts is not None:
            # 视频时间比连接时间还长，说明最早的数据在连接之前就拍了，至少早这么多。
            # 多出来的部分算成延迟：几毫秒的误差只算几毫秒，差很多时宁可高估。
            connected = arrival - self._opened_at
            self.delay = abs(connected - pts) if pts >= 0 else connected
            self._base = arrival - pts - self.delay
            self._arrival, self._pts = arrival, pts
            self._window = (arrival, arrival - pts)
            return self.delay
        if pts is None or pts == self._pts:
            self._stuck += 1
            if self._base is None or self._stuck >= self.STUCK_FRAMES:
                self.usable = False
                return None
            return self.delay + (arrival - self._arrival)
        self._stuck, self.usable = 0, True
        gone, played = arrival - self._arrival, pts - self._pts
        offset = arrival - pts
        if played < 0 or played - gone > self.delay + self.JUMP_S:
            # 时间戳回绕或跳变，差值失去意义：当作延迟没变，从这里接着算。
            self._base = offset - self.delay
            self._window, self._last_low = (arrival, offset), math.inf
        else:
            if self._settled:
                self._base += gone * self.CLOCK_DRIFT
            self._base = min(self._base, offset)
            self._settle(arrival, offset)
        self._arrival, self._pts = arrival, pts
        self.delay = offset - self._base
        return self.delay

    def _settle(self, arrival: float, offset: float) -> None:
        if self._settled:
            return
        start, low = self._window
        if arrival - start < self.SETTLE_S:
            self._window = (start, min(low, offset))
            return
        if (abs(low - self._last_low) <= self.SETTLE_TOLERANCE_S
                and low - self._base <= self._settle_limit_s):
            self._settled = True
            self._base = min(low, offset)
        self._window, self._last_low = (arrival, offset), low


class FrameSource:
    """一路视频源。`start()` 起独占采集线程，`read()` 从线程取帧。

    `capture_factory` 让单测可以注入假 capture，不依赖真实摄像头/文件。
    """

    def __init__(self, spec: SourceSpec, capture_factory=open_capture,
                 reconnect_backoff_s: float = 0.5,
                 max_backoff_s: float = 10.0,
                 stall_s: float = 5.0) -> None:
        self.spec = spec
        self._capture_factory = capture_factory
        self._reconnect_backoff_s = float(reconnect_backoff_s)
        self._max_backoff_s = float(max_backoff_s)
        self._stall_s = float(stall_s)
        # 晚到超过上限一半的画面不拿去判定，另一半留给看不到的固定延迟。
        self._max_delay_s = self._stall_s / 2
        # 刚连上时延迟是高估的，要给它时间确认，不能马上重连。
        self._max_behind_s = max(self._stall_s, 3 * DelayMeter.SETTLE_S)
        self._meter: DelayMeter | None = None
        self.size: tuple[int, int] | None = None      # 画面宽高
        self.large_picture = False
        self._queue: queue.Queue = queue.Queue(maxsize=1 if spec.is_live else 2)
        self._thread: threading.Thread | None = None
        self._stop = threading.Event()
        self._frame_id = 0
        self.frames_captured = 0
        self.frames_dropped = 0
        self.loops = 0
        self.finished = False
        self.error: str | None = None
        self.state = "idle"       # idle/connecting/ok/reconnecting/error
        self.reconnects = 0
        self.last_frame_mono: float | None = None

    # -- 生命周期 ---------------------------------------------------------
    def start(self) -> "FrameSource":
        if self._thread is not None:
            raise RuntimeError("source already started")
        self._thread = threading.Thread(
            target=self._run, name=f"capture-{self.spec.stream_id}", daemon=True)
        self._thread.start()
        return self

    def stop(self) -> None:
        self._stop.set()
        thread = self._thread
        if thread is not None and thread.is_alive():
            thread.join(timeout=5.0)
        self._thread = None

    # -- 采集线程 ---------------------------------------------------------
    def _run(self) -> None:
        """文件源放完即止；实时源断开/读失败后带退避地重开，永不放弃。

        状态机：connecting（刚起线程）→ ok → reconnecting（断流/连不上，重试
        中）。健康检查把 reconnecting 算 degraded——连不上的实时源就是故障，
        不应该被当成"还没开始"。
        """
        backoff = self._reconnect_backoff_s
        while not self._stop.is_set():
            # 打开连接要先收几秒数据做探测，网络在这期间卡住同样会积压旧画面，
            # 所以从打开之前开始计时。
            opened_at = time.monotonic()
            try:
                capture = self._capture_factory(self.spec)
            except Exception as exc:  # noqa: BLE001 - 线程里必须把异常带出来
                self.error = str(exc)
                if not self.spec.is_live:
                    self.state = "error"
                    self.finished = True
                    return
                self.state = "reconnecting"   # 从未连上也算：重连中 = 降级
                if self._stop.wait(backoff):
                    return
                backoff = min(backoff * 2, self._max_backoff_s)
                continue
            backoff = self._reconnect_backoff_s
            outcome = self._pump(capture, opened_at)
            try:
                capture.close()
            except Exception:  # noqa: BLE001
                pass
            if self._stop.is_set():
                return
            if not self.spec.is_live:
                self.finished = True
                return
            # 实时源断流：退避后重开。文件源 loop 重开在 _pump 内部处理。
            self.state = "reconnecting"
            self.reconnects += 1
            # 关键帧按固定间隔来，重连周期若与它相同，每次都接在同一个位置，永远等不到。
            jitter = random.uniform(0, min(self._stall_s, 5.0)) if outcome == "behind" else 0
            if self._stop.wait(backoff + jitter):
                return
            backoff = min(backoff * 2, self._max_backoff_s)

    def _pump(self, capture, opened_at: float) -> str:
        """从 capture 读帧直到结束。返回 stopped / eof / failed / behind。"""
        interval = 1.0 / float(self.spec.fps) if self.spec.fps else 0.0
        next_deadline = time.monotonic()
        last_arrival: float | None = None        # 只在本次连接内比较
        behind_since: float | None = None
        skip_until = 0.0
        size: tuple[int, int] | None = None
        self._meter = None
        if self.spec.kind == "rtsp" and self.spec.delay_check:
            self._meter = DelayMeter(opened_at, self._stall_s)
        while not self._stop.is_set():
            try:
                picture = capture.read()
            except SourceError as exc:
                self.error = f"{self.spec.stream_id}: {exc}"
                return "failed"
            if picture is None:
                if self.spec.loop and not self.spec.is_live:
                    # 文件放完就重开：72 h soak 需要一段连续输入，
                    # 否则源结束进程退出，容器 restart 会把"进程重启"这个
                    # soak 指标污染掉。
                    capture.close()
                    try:
                        capture = self._capture_factory(self.spec)
                    except Exception as exc:  # noqa: BLE001 - 重开失败要报出来
                        # 不捕获的话异常会从采集线程里冒掉，stats() 里
                        # error 仍是 None，整轮 soak 会被当成"源正常放完"。
                        self.error = (f"{self.spec.stream_id}: reopen failed "
                                      f"after {self.loops} loop(s): {exc}")
                        break
                    self.loops += 1
                    continue
                if self.spec.is_live:
                    self.error = f"{self.spec.stream_id}: the camera ended the stream"
                    return "failed"
                return "eof"  # 文件读完
            frame = picture.image
            captured_ns = time.monotonic_ns()
            now = captured_ns / 1e9
            if self.spec.is_live:
                # 中途换了尺寸就当成断流，重连后重新等关键帧、重新量延迟。
                if size is not None and size != frame.shape[1::-1]:
                    self.error = (f"{self.spec.stream_id}: the picture size changed from "
                                  f"{size[0]}x{size[1]} to {frame.shape[1]}x{frame.shape[0]}")
                    return "failed"
                size = frame.shape[1::-1]
                # 停顿之后，旧连接会先吐出网络和解码器里积压的旧画面，拿去判定就成了
                # 假的新结果。所以整条连接丢掉重开。
                if last_arrival is not None and now - last_arrival > self._stall_s:
                    self.error = (f"{self.spec.stream_id}: no frame for "
                                  f"{now - last_arrival:.1f}s")
                    return "failed"
                if last_arrival is None and now - opened_at > self._stall_s:
                    # 第一帧来得慢，这段时间的画面可能都积压着。没有时间戳时只能按
                    # 时间跳过，留两倍时间把它们放完。
                    skip_until = now + 2 * (now - opened_at)
                last_arrival = now
                delay, had_timestamps = None, False
                if self._meter is not None:
                    had_timestamps = bool(self._meter.usable)
                    delay = self._meter.update(now, picture.time_s)
                if delay is None:
                    if had_timestamps and behind_since is not None:
                        # 已知画面晚到，时间戳却停了：不能关掉检查就放行。
                        self.error = (f"{self.spec.stream_id}: video timestamps stopped "
                                      "while the video was behind")
                        return "failed"
                    delay, too_old = 0.0, now < skip_until
                    behind_since = None
                else:
                    too_old = delay > self._max_delay_s
                    behind_since = (behind_since or now) if too_old else None
                if too_old:
                    self.frames_dropped += 1
                    if self.state == "ok":
                        self.state = "stalled"
                        self.error = (f"{self.spec.stream_id}: video is "
                                      f"{delay:.1f}s behind")
                    if behind_since and now - behind_since > self._max_behind_s:
                        self.error = (f"{self.spec.stream_id}: video stayed "
                                      f"{delay:.1f}s behind; reconnecting. If the "
                                      "network is fine, shorten the camera's keyframe "
                                      "interval to 1-2 s. If that does not help, its video "
                                      "clock may run slow: set delay_check to false for "
                                      "this source")
                        return "behind"
                    continue
                captured_ns -= int(delay * 1e9)
            self.error = None
            self.last_frame_mono = now   # 先于 state，health() 依赖这个顺序
            self.state = "ok"
            self._note_size(int(frame.shape[1]), int(frame.shape[0]))
            meta = FrameMeta(
                stream_id=self.spec.stream_id,
                frame_id=self._frame_id,
                width=int(frame.shape[1]),
                height=int(frame.shape[0]),
                capture_ns=captured_ns,
            )
            self._frame_id += 1
            self.frames_captured += 1
            self._offer(frame, meta)
            if interval > 0.0 and not self.spec.is_live:
                next_deadline += interval
                delay = next_deadline - time.monotonic()
                if delay > 0:
                    time.sleep(delay)
                else:
                    next_deadline = time.monotonic()
        return "stopped"

    def _note_size(self, width: int, height: int) -> None:
        if self.size == (width, height):
            return
        self.size = (width, height)
        self.large_picture = width * height > LARGE_PIXELS
        if self.large_picture:
            LOGGER.warning("%s: the picture is %dx%d. Decoding it can be too slow for this "
                           "device; use a stream of 1920x1080 or smaller",
                           self.spec.stream_id, width, height)

    def _offer(self, frame: np.ndarray, meta: FrameMeta) -> None:
        """实时源丢旧帧，文件源等下游。"""
        if self.spec.is_live:
            while True:
                try:
                    self._queue.put_nowait((frame, meta))
                    return
                except queue.Full:
                    try:
                        self._queue.get_nowait()
                        self.frames_dropped += 1
                    except queue.Empty:
                        pass
        while not self._stop.is_set():
            try:
                self._queue.put((frame, meta), timeout=0.2)
                return
            except queue.Full:
                continue

    # -- 消费端 -----------------------------------------------------------
    def read(self, timeout: float = 1.0) -> tuple[np.ndarray, FrameMeta] | None:
        """取一帧；超时或源已结束返回 None。"""
        try:
            return self._queue.get(timeout=timeout)
        except queue.Empty:
            return None

    @property
    def exhausted(self) -> bool:
        """采集线程已结束且缓冲取空。实时源永不结束（断了会重连）。"""
        if self.spec.is_live and not self._stop.is_set():
            return False
        return self.finished and self._queue.empty()

    def stats(self) -> dict[str, Any]:
        state, error = self.state, self.error
        # 断流后 read() 可能阻塞几十秒，这段时间采集线程的状态仍是 ok，
        # 所以按最近一帧的时间判断是否停滞。
        if self.spec.is_live and state == "ok":
            age = time.monotonic() - self.last_frame_mono
            if age > self._stall_s:
                state, error = "stalled", f"no frame for {age:.0f}s"
        return {
            "stream_id": self.spec.stream_id,
            "kind": self.spec.kind,
            "uri": redact_uri(self.spec.uri),
            "live": self.spec.is_live,
            "state": state,
            "reconnects": self.reconnects,
            "frames_captured": self.frames_captured,
            "frames_dropped": self.frames_dropped,
            "loops": self.loops,
            "finished": self.finished,
            "error": error,
            "delay_check": self._delay_check(),
            "size": list(self.size) if self.size else None,
            "large_picture": self.large_picture,
        }

    def _delay_check(self) -> str:
        """能不能发现画面晚到：ok / waiting（还没连上）/ unavailable / off。"""
        if self.spec.kind != "rtsp" or not self.spec.delay_check:
            return "off"
        if self._meter is None:
            return "waiting" if self.state in ("idle", "connecting", "reconnecting"
                                               ) else "unavailable"
        return {None: "waiting", True: "ok", False: "unavailable"}[self._meter.usable]


def build_sources(config: dict[str, Any], capture_factory=open_capture
                  ) -> list[FrameSource]:
    """按 config 的 `sources[]` 建全部源，不 start。"""
    stale_s = stale_frame_s(config.get("modbus", {}))
    return [FrameSource(SourceSpec.from_config(entry), capture_factory,
                        stall_s=stale_s)
            for entry in config["sources"]]
