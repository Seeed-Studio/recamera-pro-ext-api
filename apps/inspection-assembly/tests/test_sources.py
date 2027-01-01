"""采集源：kind 切换、实时源丢旧帧、文件源不丢帧、打不开时报错。

流程用假 capture 注入；解码用小段真实码流，不依赖摄像头。
"""
from __future__ import annotations

import time
from pathlib import Path

import numpy as np
import pytest

from core_inspection import sources, video
from core_inspection.sources import DelayMeter, FrameSource, SourceSpec, build_sources
from core_inspection.video import Picture, SourceError, UsbCamera, VideoReader


class FakeCapture:
    """按帧数产帧，读完返回 None，模拟文件结束。"""

    def __init__(self, frames: int = 5, size=(32, 24)) -> None:
        self.total = frames
        self.index = 0
        self.size = size
        self.closed = False

    def read(self):
        if self.index >= self.total:
            return None
        frame = np.full((self.size[1], self.size[0], 3), self.index % 255,
                        dtype=np.uint8)
        frame[:, self.size[0] // 2:] = 255       # 有明暗，不然算无效画面
        self.index += 1
        return Picture(frame)

    def close(self):
        self.closed = True


def factory_for(capture):
    return lambda spec: capture


def test_kind_inference_per_source():
    specs = [SourceSpec.from_config(entry) for entry in (
        {"stream_id": "a", "uri": "rtsp://host:8554/s"},
        {"stream_id": "b", "uri": "/dev/video0"},
        {"stream_id": "c", "uri": "/data/clip.mp4"},
    )]
    assert [spec.kind for spec in specs] == ["rtsp", "usb", "file"]
    assert [spec.is_live for spec in specs] == [True, True, False]


def test_explicit_kind_wins_over_inference():
    spec = SourceSpec.from_config({"stream_id": "a", "uri": "/data/clip.mp4",
                                   "kind": "rtsp"})
    assert spec.kind == "rtsp" and spec.is_live


def test_file_source_delivers_every_frame():
    capture = FakeCapture(frames=7)
    source = FrameSource(SourceSpec("f", "/data/clip.mp4", "file"),
                         factory_for(capture)).start()
    seen = []
    deadline = time.monotonic() + 5
    while time.monotonic() < deadline and not source.exhausted:
        item = source.read(timeout=0.2)
        if item is not None:
            seen.append(item[1].frame_id)
    source.stop()
    assert seen == list(range(7))
    assert source.frames_dropped == 0
    assert capture.closed


def test_live_source_drops_stale_frames():
    capture = FakeCapture(frames=200)
    source = FrameSource(SourceSpec("l", "rtsp://x/y", "rtsp"),
                         factory_for(capture)).start()
    time.sleep(0.3)  # 让采集线程跑在前面，队列只有 1 格
    item = source.read(timeout=1.0)
    source.stop()
    assert item is not None
    assert source.frames_dropped > 0
    assert source.frames_captured > 1


def test_frame_meta_carries_capture_timestamp_and_size():
    capture = FakeCapture(frames=1, size=(64, 48))
    source = FrameSource(SourceSpec("f", "/data/clip.mp4", "file"),
                         factory_for(capture)).start()
    item = source.read(timeout=2.0)
    source.stop()
    assert item is not None
    frame, meta = item
    assert (meta.width, meta.height) == (64, 48)
    assert frame.shape == (48, 64, 3)
    assert meta.capture_ns > 0
    assert meta.stream_id == "f"


def test_open_failure_is_reported_not_raised_in_thread():
    def failing(spec):
        raise SourceError("boom")

    source = FrameSource(SourceSpec("f", "/data/none.mp4", "file"),
                         failing).start()
    deadline = time.monotonic() + 2
    while time.monotonic() < deadline and not source.finished:
        time.sleep(0.02)
    source.stop()
    assert source.finished
    assert source.error == "boom"
    assert source.exhausted


def test_build_sources_from_config():
    config = {"sources": [
        {"stream_id": "a", "uri": "rtsp://x/y"},
        {"stream_id": "b", "uri": "/data/clip.mp4", "kind": "file"},
    ]}
    sources = build_sources(config, factory_for(FakeCapture()))
    assert [s.spec.stream_id for s in sources] == ["a", "b"]
    assert [s.spec.kind for s in sources] == ["rtsp", "file"]


def test_double_start_is_rejected():
    source = FrameSource(SourceSpec("f", "/data/clip.mp4", "file"),
                         factory_for(FakeCapture(frames=1))).start()
    with pytest.raises(RuntimeError):
        source.start()
    source.stop()


def test_file_source_loop_reopens_at_eof():
    """`loop: true` 的文件源读完重开，不结束——72 h soak 靠它拿连续输入。"""
    captures: list[FakeCapture] = []

    def factory(_spec):
        capture = FakeCapture(frames=3)
        captures.append(capture)
        return capture

    spec = SourceSpec.from_config({"stream_id": "f", "uri": "/data/clip.mp4",
                                   "kind": "file", "loop": True})
    assert spec.loop is True
    source = FrameSource(spec, factory).start()
    try:
        frames = [source.read(timeout=2.0) for _ in range(7)]
    finally:
        source.stop()
    assert all(item is not None for item in frames)
    assert source.loops >= 2          # 3 帧一轮，取 7 帧至少重开两次
    assert source.stats()["loops"] == source.loops
    assert len(captures) >= 3         # 每次重开都新建了 capture
    assert captures[0].closed is True


def test_file_source_without_loop_still_finishes():
    capture = FakeCapture(frames=2)
    source = FrameSource(SourceSpec("f", "/data/clip.mp4", "file"),
                         factory_for(capture)).start()
    try:
        for _ in range(2):
            assert source.read(timeout=2.0) is not None
        deadline = time.monotonic() + 2.0
        while not source.exhausted and time.monotonic() < deadline:
            time.sleep(0.01)
        assert source.exhausted is True
        assert source.loops == 0
    finally:
        source.stop()


# -- 实时源断流重连 -------------------------------------------------------
class FlakyLiveCapture:
    """先连不上（open 抛错）N 次，之后出 frames 帧然后断流。"""

    def __init__(self, open_failures: int, frames: int) -> None:
        self.open_failures = open_failures
        self.frames = frames
        self.open_calls = 0
        self.index = 0
        self.closed = False

    def read(self):
        if self.index >= self.frames:
            time.sleep(0.1)         # 断流前停一下，测试来得及看到 ok
            return None
        self.index += 1
        return Picture(np.zeros((24, 32, 3), dtype=np.uint8))

    def close(self):
        self.closed = True


def test_live_source_retries_open_with_backoff_and_recovers():
    state = {"capture": None}

    def factory(_spec):
        state["capture"].open_calls += 1
        if state["capture"].open_calls <= state["capture"].open_failures:
            raise SourceError("camera busy")
        return state["capture"]

    capture = FlakyLiveCapture(open_failures=2, frames=200)
    state["capture"] = capture
    source = FrameSource(SourceSpec("l", "rtsp://x/y", "rtsp"), factory,
                         reconnect_backoff_s=0.01).start()
    try:
        item = source.read(timeout=5.0)          # 打不开也要最终拿到帧
        assert item is not None
        assert capture.open_calls == 3           # 失败两次 + 成功一次
        assert source.stats()["state"] == "ok"
        assert source.error is None              # 恢复后旧错误要清掉
        assert source.exhausted is False         # 实时源永不结束
    finally:
        source.stop()


def test_live_source_reconnects_after_stream_loss():
    """断流不终止采集线程：退避后重开，帧继续到。"""
    captures: list[FlakyLiveCapture] = []

    def factory(_spec):
        capture = FlakyLiveCapture(open_failures=0, frames=2)
        captures.append(capture)
        return capture

    source = FrameSource(SourceSpec("l", "rtsp://x/y", "rtsp"), factory,
                         reconnect_backoff_s=0.01).start()
    try:
        seen = [source.read(timeout=5.0) for _ in range(5)]
        assert all(item is not None for item in seen)
        assert len(captures) >= 3                # 断流后重开了
        assert source.reconnects >= 2
        assert source.stats()["state"] == "ok"
        assert all(c.closed for c in captures[:-1])   # 换掉的 capture 都释放了
    finally:
        source.stop()


def test_live_source_reports_reconnecting_between_attempts():
    """连不上时状态必须是 reconnecting（健康检查据此报降级）。"""
    def factory(_spec):
        raise SourceError("camera gone")

    source = FrameSource(SourceSpec("l", "rtsp://x/y", "rtsp"), factory,
                         reconnect_backoff_s=5.0).start()
    time.sleep(0.2)
    try:
        assert source.stats()["state"] == "reconnecting"
        assert source.exhausted is False
    finally:
        source.stop()


@pytest.mark.parametrize("uri, shown", [
    ("rtsp://admin:p@ss/w0rd@192.168.1.64:554/ch1", "rtsp://***@192.168.1.64:554/ch1"),
    ("rtsp://192.168.1.64/ch1", "rtsp://192.168.1.64/ch1"),
    ("/data/clip.mp4", "/data/clip.mp4"),
])
def test_credentials_never_reach_stats(uri, shown):
    source = FrameSource(SourceSpec("cam", uri, "file"))
    assert source.stats()["uri"] == shown


OLD, NEW = 2, 3


class Clock:
    """假时钟：sleep 直接拨快时间，结果不受机器负载影响。"""

    now = 1000.0

    def monotonic(self):
        return self.now

    def monotonic_ns(self):
        return int(self.now * 1e9)

    def sleep(self, seconds):
        self.now += seconds


def judged_frames(*connections, stall_s=0.2, open_s=()):
    """逐条连接喂 (读一帧要多久, 画面[, 视频时间])，返回交给下游的画面和 source。

    `open_s` 是每次打开连接要花的时间。给了视频时间的连接才带时间戳。
    全程用假时钟，不真的等待。
    """
    time = Clock()

    class Capture:
        def __init__(self, steps):
            self.steps = iter(steps)

        def read(self):
            delay, value, *pts = next(self.steps, (0, None))
            time.sleep(delay)
            if value is None:
                if not pending:
                    source._stop.set()
                return None
            return Picture(np.full((4, 4, 3), value, dtype=np.uint8), *pts)

        def close(self):
            pass

    pending = [Capture(steps) for steps in connections]
    opening = iter(open_s)

    def connect(spec):
        if not pending:
            source._stop.set()
            raise SourceError("no more connections")
        time.sleep(next(opening, 0))
        return pending.pop(0)

    source = FrameSource(SourceSpec("cam", "rtsp://x/y", "rtsp"), connect,
                         reconnect_backoff_s=0.01, stall_s=stall_s)
    kept = []
    source._offer = lambda frame, meta: kept.append(int(frame[0, 0, 0]))
    source.errors = []
    wait = source._stop.wait
    source._stop.wait = lambda s: source.errors.append(source.error) or wait(0)
    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(sources, "time", time)
        source._run()
    return kept, source


@pytest.mark.parametrize("decode_s", [0.0, 0.03])
def test_old_frames_after_a_stall_go_with_their_connection(decode_s):
    """停顿后旧连接里积压的旧画面一帧都不能留，不管解码多慢、要多久才吐完。"""
    # 积压 30 帧：解码慢时要 0.9 秒才吐完，比 0.2.0 丢弃的 0.5 秒长。
    kept, source = judged_frames([(0, 1), (0.4, OLD)] + [(decode_s, OLD)] * 30,
                                 [(0, NEW), (0, NEW)])
    assert kept == [1, NEW, NEW]
    assert source.reconnects == 1


# 断网发生在重连途中：打开连接时卡住，或者卡在第一帧。积压的旧画面随后快速吐出。
BURST = [(0.01, OLD, n * 0.1) for n in range(8)]
LIVE = [(0.05, NEW, 0.8 + n * 0.05) for n in range(12)]


def without_timestamps(steps):
    return [step[:2] for step in steps]


@pytest.mark.parametrize("strip", [list, without_timestamps])
@pytest.mark.parametrize("open_s, first_s", [(0.8, 0.0), (0.0, 0.8)])
def test_backlog_from_a_stall_while_connecting_is_not_judged(strip, open_s, first_s):
    steps = strip([(first_s, OLD, 0.0)] + BURST[1:])
    kept, source = judged_frames(steps, open_s=[open_s])
    assert kept == []
    assert source.frames_dropped == len(steps)


@pytest.mark.parametrize("strip", [list, without_timestamps])
def test_repeated_outages_while_connecting_never_let_old_frames_through(strip):
    """第一帧很慢的连接不能因为上一次也慢就放行。"""
    first_slow = strip([(0.8, OLD, 0.0)] + BURST[1:])
    kept, _ = judged_frames(first_slow, first_slow, strip(BURST), strip(BURST),
                            open_s=[0, 0, 0.8, 0.8])
    assert kept == []


def test_slow_start_with_timestamps_recovers_once_the_backlog_is_gone():
    """低帧率摄像头打开就要好几秒。放完积压就能判定，不用重连。"""
    kept, source = judged_frames(BURST + LIVE, open_s=[0.8], stall_s=0.7)
    assert kept.count(OLD) == 2 and kept.count(NEW) == 12    # 最后 2 帧晚到不足 0.35 秒
    assert source.reconnects == 0


def test_slow_start_without_timestamps_recovers_after_a_pause():
    kept, source = judged_frames([(0.3, OLD)] + [(0.05, NEW)] * 20)
    assert OLD not in kept and 8 <= kept.count(NEW) <= 9     # 跳过 0.6 秒，即 11 或 12 帧
    assert source.reconnects == 0


def test_source_slower_than_the_limit_keeps_delivering():
    """帧间隔一直超过上限：每次重连后仍有一帧，不会断供。"""
    kept, _ = judged_frames(*[[(0, n), (0.3, 99)] for n in (1, 2, 3)])
    assert kept == [1, 2, 3]


def test_stall_limit_is_the_stale_frame_limit():
    """fps 只是期望值，不能放宽上限，否则这段时间里的旧画面又会被当成新的。"""
    config = {"sources": [{"stream_id": "cam", "uri": "rtsp://x/y", "fps": 0.2}],
              "modbus": {"stale_frame_s": 7.0}}
    assert build_sources(config)[0]._stall_s == 7.0


def test_live_queue_holds_one_frame():
    """排队的画面都是旧的：取到的必须是最新一帧，后面也没有别的了。"""
    source = FrameSource(SourceSpec("l", "rtsp://x/y", "rtsp"))
    for n in range(5):
        source._offer(np.full((2, 2, 3), n, np.uint8), None)
    assert source.read(timeout=0)[0][0, 0, 0] == 4
    assert source.read(timeout=0) is None


# -- 画面延迟 -------------------------------------------------------------
def delays(frames, opened_at=100.0):
    """喂 (到达时刻, 视频时间)，返回每一帧估计的延迟。"""
    meter = DelayMeter(opened_at, 5.0)
    return [meter.update(opened_at + arrival, pts) for arrival, pts in frames], meter


def steady(seconds, start=0.0, pts=0.0, fps=10, speed=1.0):
    """`speed` 是视频时间相对到达时间的快慢，小于 1 就是越来越晚。"""
    return [(start + n / fps, pts + speed * n / fps) for n in range(int(seconds * fps))]


def test_delay_grows_when_the_link_is_slower_than_the_video():
    got, _ = delays(steady(10) + steady(10, start=10, pts=10, speed=0.7))
    assert max(got[:100]) < 0.05
    assert got[-1] == pytest.approx(0.3 * 10, abs=0.15)


def test_frames_queued_while_opening_count_as_late_until_drained():
    """打开花了 8 秒，攒了 7.5 秒的画面，0.8 秒内放完，之后正常。"""
    burst = [(8 + n * 0.01, n * 0.1) for n in range(76)]
    got, _ = delays(burst + steady(5, start=8.8, pts=7.6))
    assert got[0] == pytest.approx(8.0)
    assert got[75] == pytest.approx(1.25, abs=0.01)     # 还没确认放完，按高估的算
    assert got[-1] == pytest.approx(0.0, abs=0.01)


def test_a_pause_while_draining_is_not_mistaken_for_live():
    """积压没放完又断了 3 秒：不能把这一刻当成没有延迟。"""
    drain = [(8 + n * 0.01, n * 0.1) for n in range(20)]
    got, _ = delays(drain + [(11.2, 2.0)])
    assert got[-1] == pytest.approx(9.2, abs=0.01)


@pytest.mark.parametrize("wait", [4.0, 12.0, 20.0])
def test_waiting_for_a_keyframe_is_not_delay(wait):
    """关键帧间隔长：连上后等了很久才有第一帧，但视频时间也走了这么久。

    实测探测 1 秒时，第一帧的视频时间比连接时间少约 1.3 秒。"""
    got, _ = delays(steady(5, start=wait, pts=wait - 1.3))
    assert max(got) < 1.4


def test_backlog_behind_a_late_keyframe_still_counts():
    """等关键帧期间网络又卡了 8 秒：只有视频时间走过的部分不算延迟。"""
    got, _ = delays(steady(5, start=20, pts=12 - 1.3))
    assert min(got) > 9


@pytest.mark.parametrize("pts", [30.0, -5.0, 1e14])
def test_impossible_first_timestamp_is_overestimated(pts):
    got, _ = delays([(8.0, pts)])
    assert got[0] >= 8.0


@pytest.mark.parametrize("extra", [-0.3, -0.005, 0.0, 0.005, 0.3, 2.0])
@pytest.mark.parametrize("wait", [12.0, 15.0, 20.0])
def test_video_time_close_to_the_wait_is_not_delay(wait, extra):
    """等到关键帧时，视频时间和连接时间几乎相等，多几毫秒少几毫秒结果要一样。"""
    frames = [(wait, NEW, wait + extra)] + [
        (0.1, NEW, wait + extra + n * 0.1) for n in range(1, 100)]
    kept, source = judged_frames(frames, stall_s=5.0)
    assert kept.count(NEW) == 100 and source.reconnects == 0


@pytest.mark.parametrize("keyframe_s", [4, 10, 12, 20])
@pytest.mark.parametrize("phase", range(6))
def test_long_keyframe_interval_gets_results_without_reconnecting(keyframe_s, phase):
    wait = 1.3 + keyframe_s * phase / 6
    frames = [(wait, NEW, wait - 1.3)] + [
        (0.1, NEW, wait - 1.3 + n * 0.1) for n in range(1, 100)]
    kept, source = judged_frames(frames, stall_s=5.0)
    assert kept.count(NEW) == 100 and source.reconnects == 0


def test_reconnects_after_falling_behind_are_not_periodic(monkeypatch):
    """重连周期不能和关键帧间隔锁在一起；普通断流重连不用多等。"""
    waits = []
    monkeypatch.setattr(sources.random, "uniform", lambda low, high: waits.append(high) or 0)
    stuck = [(14.0, OLD, 0.0)] + [(0.1, OLD, n * 0.1) for n in range(1, 300)]
    judged_frames(stuck, [(0.1, 1), (9.0, OLD)], [(0.1, NEW)], stall_s=5.0)
    assert waits == [5.0]


@pytest.mark.parametrize("speed", [0.975, 1.0, 1.025])
def test_a_constant_backlog_is_never_taken_for_live(speed):
    """积压 14 秒后带宽约等于码率：延迟几乎不变，但画面一直是旧的。"""
    got, _ = delays(steady(20, start=14, speed=speed))
    assert min(got) > 13


def test_constant_backlog_reconnects_instead_of_judging_old_frames():
    stuck = [(14.0, OLD, 0.0)] + [(0.1, OLD, n * 0.1) for n in range(1, 300)]
    kept, source = judged_frames(stuck, [(0.1, NEW, n * 0.1) for n in range(50)],
                                 stall_s=5.0)
    assert OLD not in kept and kept.count(NEW) == 50
    assert source.reconnects == 1


def test_one_frame_per_second_camera_gets_results():
    """打开要 8 秒，先吐出攒下的 5 帧，之后每秒一帧、固定晚 3 秒：不能反复重连。"""
    frames = [(0.01, OLD, float(n)) for n in range(5)] + [
        (1.0, NEW, 5.0 + n) for n in range(40)]
    kept, source = judged_frames(frames, open_s=[8.0], stall_s=5.0)
    assert kept.count(NEW) >= 30
    assert source.reconnects == 0


@pytest.mark.parametrize("jump", [-95443.7, -3.0, 3.0, 5000.0])
def test_timestamp_jumps_are_not_delay(jump):
    """RTP 时间戳回绕、摄像头改时间：差值突变，但画面没有晚到。"""
    got, _ = delays(steady(5) + steady(5, start=5, pts=5 + jump))
    assert max(got) < 0.05


def test_delay_survives_a_timestamp_jump():
    """跳变不能把已经积累的延迟清零。"""
    slow = steady(5) + steady(10, start=5, pts=5, speed=0.7)
    got, _ = delays(slow + steady(1, start=15, pts=9000))
    assert got[-1] == pytest.approx(3.0, abs=0.15)


@pytest.mark.parametrize("pts", [None, 0.0])
def test_missing_or_frozen_timestamps_turn_the_check_off(pts):
    got, meter = delays([(n * 0.1, pts) for n in range(20)])
    assert got[-1] is None and meter.usable is False


def test_settles_on_a_jittery_link_after_a_slow_handshake():
    """摄像头 3 秒才应答，之后每帧随机晚到 0 到 0.4 秒：6 秒内要确认没有积压。"""
    rng = np.random.default_rng(1)
    got, _ = delays([(3 + n * 0.1 + rng.uniform(0, 0.4), n * 0.1) for n in range(100)])
    assert got[0] > 2.5 and max(got[60:]) < 0.5


@pytest.mark.parametrize("fps", [0.5, 4, 30])
def test_normal_jitter_and_clock_drift_are_not_delay(fps):
    """抖动 80 毫秒、摄像头时钟慢万分之二，跑 10 小时也不能误判。"""
    step = 1 / fps if fps < 1 else 1.0
    frames = [(t * step + (0.08 if t % 3 else 0), t * step * 0.9998)
              for t in range(int(36000 / step))]
    got, _ = delays(frames)
    assert max(got) < 0.5


def test_late_video_is_not_judged_and_ends_in_a_reconnect(monkeypatch):
    """延迟超过上限一半就不判定；一直降不下来就重连。"""
    monkeypatch.setattr(DelayMeter, "SETTLE_S", 0.2)
    slow = [(0.02, 1, n * 0.02) for n in range(10)] + [
        (0.05, OLD, 0.2 + n * 0.005) for n in range(60)]
    kept, source = judged_frames(slow, [(0, NEW, 0.0)], stall_s=0.8)
    assert kept[:10] == [1] * 10 and kept[-1] == NEW
    assert 1 <= kept.count(OLD) <= 12     # 上限 0.4 秒，每帧多晚 0.045 秒
    assert source.frames_dropped < 45     # 落后 0.8 秒就重连，不等这条连接放完
    assert source.reconnects == 1
    assert "keyframe interval" in source.errors[0]
    assert "set delay_check to false" in source.errors[0]


def test_timestamps_that_stop_while_behind_force_a_reconnect():
    """已知落后 3 秒多，时间戳停住：不能关掉检查就放行。"""
    behind = [(0.1, 1, n * 0.1) for n in range(50)] + [(3.5, OLD, 5.0)]
    frozen = [(0.1, OLD, 5.0)] * 20
    kept, source = judged_frames(behind + frozen, [(0.1, NEW, 0.0)], stall_s=5.0)
    assert OLD not in kept and kept[-1] == NEW
    assert "timestamps stopped" in source.errors[0]


def test_camera_that_never_had_timestamps_is_not_reconnected_for_it():
    """打开慢、时间戳一直是 0：没有「已知落后」，不能反复重连。"""
    kept, source = judged_frames([(0.1, NEW, 0.0)] * 60, open_s=[3.0], stall_s=5.0)
    assert kept.count(NEW) >= 55 and source.reconnects == 0


def test_capture_time_is_when_the_frame_was_taken():
    """晚到 1 秒的画面，采集时刻也要早 1 秒，否则 OK 会多保持 1 秒。"""
    source = FrameSource(SourceSpec("cam", "rtsp://x/y", "rtsp"), stall_s=10.0)
    metas = []
    source._offer = lambda frame, meta: metas.append(meta)

    class Capture:
        def read(self):
            source._stop.set()
            return Picture(np.zeros((4, 4, 3), np.uint8), 0.0)

    now = time.monotonic()
    source._pump(Capture(), now - 1.0)
    assert metas[0].capture_ns / 1e9 == pytest.approx(now - 1.0, abs=0.05)


@pytest.mark.parametrize("entry, state", [
    ({"uri": "rtsp://x/y"}, "waiting"),
    ({"uri": "rtsp://x/y", "delay_check": False}, "off"),
    ({"uri": "/dev/video0"}, "off"),
])
def test_stats_say_whether_delay_is_checked(entry, state):
    source = FrameSource(SourceSpec.from_config({"stream_id": "cam", **entry}))
    assert source.stats()["delay_check"] == state


def test_stats_report_unusable_timestamps():
    _, source = judged_frames([(0, 1), (0, 1)])
    assert source.stats()["delay_check"] == "unavailable"
    _, source = judged_frames([(0, 1, 0.0), (0.01, 1, 0.01)])
    assert source.stats()["delay_check"] == "ok"


@pytest.mark.parametrize("entry", [
    {"uri": "http://cam/video.mjpg"}, {"uri": " HTTPS://cam/v"}, {"uri": "rtmp://cam/v"},
    {"uri": "rtsp://cam/v", "kind": "file"},
])
def test_network_addresses_are_refused_as_files(entry):
    with pytest.raises(ValueError, match="cannot be used as a file source"):
        SourceSpec.from_config({"stream_id": "cam", **entry})


def test_plain_and_file_urls_are_still_files():
    for uri in ("/data/clip.mp4", "file:///data/clip.mp4"):
        assert SourceSpec.from_config({"stream_id": "f", "uri": uri}).kind == "file"


# -- 取画面：真实码流 -------------------------------------------------------
CLIP = Path(__file__).parent / "data" / "plain-i-frames.h265"


def pictures_of(reader):
    while (picture := reader.read()) is not None:
        yield picture
    reader.close()


def join_after(clip, path, skip):
    """从第 `skip` 帧之后接入：只留编码参数和后面的画面。"""
    units = [b"\0\0\1" + unit for unit in clip.read_bytes().split(b"\0\0\1")[1:]]
    pictures = [i for i, unit in enumerate(units) if (unit[3] >> 1) & 63 < 32]
    path.write_bytes(b"".join(units[:pictures[0]] + units[pictures[skip]:]))
    return path


@pytest.mark.parametrize("skip", [20, 49])
def test_only_pictures_from_the_first_keyframe_on_are_given(tmp_path, skip):
    """第 15、35、55 帧是普通 I 帧，第 50 帧才是关键帧。

    普通 I 帧之后的画面仍引用没收到的画面，解出来是坏的，放行就会被判成合格。
    """
    intact = [p.image.tobytes() for p in pictures_of(VideoReader(str(CLIP), live=False))]
    joined = join_after(CLIP, tmp_path / "joined.h265", skip)
    kept = [p.image.tobytes() for p in pictures_of(VideoReader(str(joined), live=True))]
    assert len(intact) == 80 and kept == intact[50:]


def test_a_stream_without_keyframes_gives_no_picture(tmp_path):
    reader = VideoReader(str(join_after(CLIP, tmp_path / "joined.h265", 52)), live=False)
    with pytest.raises(SourceError, match="has no keyframe. Set the camera's keyframe interval"):
        reader.read()


def test_waiting_for_a_keyframe_has_a_limit(tmp_path, monkeypatch):
    monkeypatch.setattr(video, "KEYFRAME_WAIT_S", -1.0)
    reader = VideoReader(str(join_after(CLIP, tmp_path / "joined.h265", 20)), live=True)
    with pytest.raises(SourceError, match="no keyframe within"):
        reader.read()


def write_video(path, size, frames=12, codec="libx264", first_pts=0, **stream_options):
    import av
    with av.open(str(path), "w") as container:
        stream = container.add_stream(codec, rate=10)
        stream.width, stream.height = size
        stream.pix_fmt = "yuvj420p" if codec == "mjpeg" else "yuv420p"
        for name, value in stream_options.items():
            setattr(stream, name, value)
        for n in range(frames):
            image = np.zeros((size[1], size[0], 3), np.uint8)
            image[:, :size[0] // 2] = 40 + 10 * n
            frame = av.VideoFrame.from_ndarray(image, format="bgr24")
            frame.pts = first_pts + n
            container.mux(stream.encode(frame))
        container.mux(stream.encode())
    return path


def test_video_time_starts_at_the_first_data(tmp_path):
    path = write_video(tmp_path / "late.mkv", (64, 48), first_pts=70)
    times = [p.time_s for p in pictures_of(VideoReader(str(path), live=False))]
    assert times == pytest.approx([n / 10 for n in range(12)], abs=0.01)


@pytest.mark.parametrize("codec, options, types", [
    ("libx264", "slices=4:keyint=6:scenecut=0", (1, 5)),
    ("libx265", "slices=4:keyint=6:scenecut=0:log-level=none", range(32))])
def test_joining_in_the_middle_of_a_keyframe_waits_for_the_next(tmp_path, codec, options, types):
    """第一个关键帧少了开头的切片：解码器不报错，画面却是坏的，要等下一个关键帧。"""
    name = codec.removeprefix("lib")
    path = write_video(tmp_path / f"a.{name.replace('x', 'h')}", (256, 256), codec=codec,
                       options={f"{name}-params": options})
    units = path.read_bytes().split(b"\0\0\1")[1:]
    kind = (lambda u: u[0] & 31) if codec == "libx264" else (lambda u: (u[0] >> 1) & 63)
    first = next(i for i, unit in enumerate(units) if kind(unit) in types)
    path.write_bytes(b"".join(b"\0\0\1" + u for i, u in enumerate(units) if i != first))
    kept = list(pictures_of(VideoReader(str(path), live=True)))
    assert len(kept) == 6


def reader_of(packets, codec="h264"):
    """换掉 VideoReader 里的码流：packets 是 (时间戳, 是否关键帧, 数据)。"""
    class Frame:
        rotation = 0

        def __init__(self, pts, key):
            self.pts, self.key_frame = pts, key

        def reformat(self, **_kw):
            return self

        def to_ndarray(self):
            return np.zeros((4, 4, 3), np.uint8)

    class Packet:
        def __init__(self, pts, key, data=b""):
            self.pts, self.key, self.data = pts, key, data

        def __bytes__(self):
            return self.data

        def decode(self):
            return [Frame(self.pts, self.key)]

    reader = VideoReader(str(CLIP), live=True)
    reader._container.close()
    reader._container = type("Container", (), {
        "demux": lambda _s, _v: iter([Packet(*p) for p in packets]), "close": lambda _s: None})()
    reader._stream = type("Stream", (), {
        "time_base": 0.1, "codec_context": type("Codec", (), {"name": codec})})()
    return reader


TOP, LOWER, PARAMETERS = b"\0\0\1\x65\x88", b"\0\0\1\x65\x08", b"\0\0\1\x67\x42"


@pytest.mark.parametrize("data, times", [
    ([TOP + LOWER, TOP], [0.0, 1.0]),
    ([PARAMETERS, PARAMETERS + TOP], [0.0, 1.0]),
    ([LOWER + LOWER, LOWER, TOP], [2.0])])       # 接在一帧中间：丢到下一帧开头
def test_joining_starts_at_the_top_of_a_picture(data, times):
    reader = reader_of([(n * 10, True, d) for n, d in enumerate(data)])
    assert [p.time_s for p in pictures_of(reader)] == times


def test_a_picture_without_its_start_ends_the_connection():
    """FFmpeg 把乱序的切片拆成几包，少了开头也不报错：要自己发现。"""
    reader = reader_of([(0, True, TOP + LOWER), (10, False, LOWER), (20, False, TOP)])
    assert reader.read().time_s == 0.0
    with pytest.raises(SourceError, match="out of order.*Main or High profile"):
        reader.read()


@pytest.mark.parametrize("packets, times", [
    # 摄像头一连上就发关键帧：第一包没有时间戳，不能让延迟检查就此关掉
    ([(None, True), (10, False), (20, False), (30, False)], [0.0, 0.0, 1.0, 2.0]),
    # 等关键帧期间收到的数据也算时间
    ([(None, False), (10, False), (20, False), (30, True), (40, False)], [2.0, 3.0]),
    # 中间缺一个
    ([(10, True), (None, False), (30, False)], [0.0, None, 2.0]),
    ([(None, True), (None, False)], [0.0, 0.0]),
])
def test_first_packet_without_a_timestamp(packets, times):
    assert [p.time_s for p in pictures_of(reader_of(packets))] == times


def test_a_size_change_shows_in_the_picture_and_reconnects(tmp_path):
    """同一条连接里换了分辨率：每张都是真实尺寸，变了就重连，不判定。"""
    path = tmp_path / "both.h264"
    path.write_bytes(write_video(tmp_path / "a.h264", (64, 48)).read_bytes()
                     + write_video(tmp_path / "b.h264", (128, 96)).read_bytes())
    sizes = [p.image.shape[:2] for p in pictures_of(VideoReader(str(path), live=True))]
    assert sizes == [(48, 64)] * 12 + [(96, 128)] * 12

    source = FrameSource(SourceSpec("cam", str(path), "rtsp"))
    kept, errors = [], []
    source._offer = lambda frame, meta: kept.append(frame.shape[:2])
    source._stop.wait = lambda _s: errors.append(source.error) or source._stop.set() or True
    source._run()
    assert kept == [(48, 64)] * 12
    assert source.reconnects == 1 and errors == ["cam: the picture size changed from 64x48 to 128x96"]


@pytest.mark.parametrize("name, codec", [
    ("a.mp4", "mpeg4"), ("a.avi", "mjpeg"), ("a.mkv", "libx264")])
def test_video_files_can_be_read(tmp_path, name, codec):
    path = write_video(tmp_path / name, (64, 48), codec=codec)
    images = [p.image for p in pictures_of(VideoReader(f"file:{path}", live=False))]
    assert len(images) == 12
    assert images[0][24, 10].tolist() == pytest.approx([40] * 3, abs=6)


def test_errors_never_carry_the_password():
    source = FrameSource(SourceSpec("cam", "rtsp://admin:s3cret@127.0.0.1:1/ch1", "rtsp"))
    errors = []
    source._stop.wait = lambda _s: errors.append(source.error) or source._stop.set() or True
    source._run()
    assert "Connection refused" in errors[0] and "rtsp://***@127.0.0.1" in errors[0]
    assert "s3cret" not in errors[0]


def test_a_missing_file_is_reported():
    with pytest.raises(SourceError, match="cannot open source f .*No such file"):
        sources.open_capture(SourceSpec("f", "/nowhere/clip.mp4", "file"))


def test_usb_camera_tolerates_short_failures(monkeypatch):
    cv2 = pytest.importorskip("cv2")
    answers = [(False, None)] * 3 + [(True, np.zeros((4, 4, 3), np.uint8))]
    settings = {}

    class Capture:
        def __init__(self, index, backend):
            assert (index, backend) == (2, cv2.CAP_V4L2)

        def isOpened(self):
            return True

        def set(self, prop, value):
            settings[prop] = value

        def read(self):
            return answers.pop(0) if answers else (False, None)

    monkeypatch.setattr(cv2, "VideoCapture", Capture)
    monkeypatch.setattr(video.time, "sleep", lambda _s: None)
    camera = sources.open_capture(SourceSpec("cam", "/dev/video2", "usb", width=640))
    assert isinstance(camera, UsbCamera) and settings[cv2.CAP_PROP_FRAME_WIDTH] == 640
    assert camera.read().time_s is None
    with pytest.raises(SourceError, match="read failures"):
        camera.read()


def test_large_pictures_are_reported(caplog):
    for size, large in (((1920, 1080), False), ((3840, 2160), True)):
        source = FrameSource(SourceSpec("cam", "rtsp://x/y", "rtsp"))
        source._note_size(*size)
        assert source.stats()["large_picture"] is large
        assert source.stats()["size"] == list(size)
    assert "1920x1080 or smaller" in caplog.text
