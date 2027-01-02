import importlib.util
import io
import os
import sys
import time
from pathlib import Path
from types import SimpleNamespace

import numpy as np
import pytest


APP_DIR = Path(__file__).parents[1]
sys.path.insert(0, str(APP_DIR))
spec = importlib.util.spec_from_file_location("inspection_rtsp_source", APP_DIR / "rtsp_source.py")
module = importlib.util.module_from_spec(spec)
spec.loader.exec_module(module)
from core_inspection.picture import FFMPEG_FROM_KEYFRAME
sys.path.remove(str(APP_DIR))


class FakeStdout:
    def __init__(self, payload):
        self.payload = bytearray(payload)
        self.closed = False

    def read(self, size):
        chunk = bytes(self.payload[: max(1, min(size, 2))])
        del self.payload[: len(chunk)]
        return chunk

    def close(self):
        self.closed = True


class FakeProcess:
    def __init__(self, payload=b"", running=True):
        self.stdout = FakeStdout(payload)
        self.stderr = io.BytesIO()
        self._running = running
        self.killed = False
        self.wait_timeout = None

    def poll(self):
        return None if self._running else 1

    def kill(self):
        self.killed = True
        self._running = False

    def wait(self, timeout=None):
        self.wait_timeout = timeout


def test_device_ffmpeg_command_omits_unsupported_timeout(monkeypatch):
    calls = {}
    proc = FakeProcess(running=False)

    def fake_popen(cmd, **kwargs):
        calls["cmd"] = cmd
        calls["kwargs"] = kwargs
        return proc

    monkeypatch.setattr(module.subprocess, "Popen", fake_popen)
    capture = module.FfmpegCapture("rtsp://camera/live/1", width=2, height=1,
                                   read_timeout_s=5)

    assert "-rw_timeout" not in calls["cmd"]
    capture.close()
    assert proc.killed


def test_read_collects_a_full_frame_and_close_ends_ffmpeg(monkeypatch):
    # The fake pipe has no file descriptor to wait on; it always has data.
    monkeypatch.setattr(module, "select",
                        SimpleNamespace(select=lambda r, w, x, timeout: (r, w, x)))
    raw = bytes(range(6))
    proc = FakeProcess(raw)
    monkeypatch.setattr(module.subprocess, "Popen", lambda *_args, **_kwargs: proc)
    capture = module.FfmpegCapture("rtsp://camera/live/1", width=2, height=1)

    frame = capture.read().image
    np.testing.assert_array_equal(frame, np.frombuffer(raw, dtype=np.uint8).reshape(1, 2, 3))
    capture.close()
    assert proc.killed
    assert proc.wait_timeout == 5
    assert proc.stdout.closed


@pytest.mark.parametrize("url", [module.DEFAULT_SUB_STREAM, "rtsp://cam/1"])
def test_every_stream_starts_at_a_keyframe(monkeypatch, url):
    calls = []
    monkeypatch.setattr(module.subprocess, "Popen",
                        lambda cmd, **kwargs: calls.append((cmd, kwargs)) or FakeProcess())
    module.FfmpegCapture(url, fps=10).close()
    [(cmd, kwargs)] = calls
    before, after = cmd[:cmd.index("-i")], cmd[cmd.index("-i"):]
    # Input options only count before -i.
    assert before == ["ffmpeg", "-loglevel", "repeat+level+warning", "-rtsp_transport", "tcp",
                      *module.INPUT_OPTIONS]
    # Without it, the own stream of a reCamera Pro counted its time from the first keyframe, and
    # the app reconnected. A test camera does not show this.
    assert "-copyts" in module.INPUT_OPTIONS
    assert after[after.index("-vsync") + 1] == "passthrough"
    filters = after[after.index("-vf") + 1]
    # Nothing before the first keyframe, however long that takes.
    assert filters.startswith(FFMPEG_FROM_KEYFRAME + ",settb=1/1000000,select=")
    assert "fps=" not in filters                    # it would repeat pictures
    writer, keyframe_writer = kwargs["pass_fds"]
    assert filters.endswith(f"file=pipe\\\\:{writer}")
    # A copy of the first keyframe only, after the pictures.
    extra = cmd[cmd.index("-") + 1:]
    assert extra[extra.index("-c") + 1] == "copy" and extra[extra.index("-frames:v") + 1] == "1"
    assert extra[-1] == f"pipe:{keyframe_writer}"


FAKE_FFMPEG = """#!{python}
import re, os, sys
writer = int(re.search(r"pipe\\\\\\\\:(\\d+)", " ".join(sys.argv))[1])
os.write(int(sys.argv[-1].split(":")[1]), {keyframe})
for line, pixel in {frames}:
    if line:
        os.write(writer, (line + "\\nk=1\\n").encode())
    sys.stdout.buffer.write(bytes([pixel]) * 6)
    sys.stdout.buffer.flush()
sys.stdin.read()
"""


def fake_ffmpeg(tmp_path, monkeypatch, script):
    fake = tmp_path / "ffmpeg"
    fake.write_text(script)
    fake.chmod(0o755)
    monkeypatch.setenv("PATH", f"{tmp_path}{os.pathsep}{os.environ['PATH']}")


WHOLE = b"\0\0\0\1\x67SPS\0\0\1\x68PPS\0\0\1\x65\x88data\0\0\1\x65\x0cdata"
CUT = b"\0\0\0\1\x67SPS\0\0\1\x68PPS\0\0\1\x65\x0cdata"      # the first slice is missing
H265 = b"\0\0\0\1\x40\x01VPS\0\0\1\x26\x01\x2fdata"


def timed_capture(tmp_path, monkeypatch, frames, keyframe=WHOLE):
    """A real child process that writes times and pictures like ffmpeg does."""
    fake_ffmpeg(tmp_path, monkeypatch,
                FAKE_FFMPEG.format(python=sys.executable, frames=frames, keyframe=keyframe))
    return module.FfmpegCapture("rtsp://cam/1", width=2, height=1, fps=10)


def test_every_frame_comes_with_its_own_time(tmp_path, monkeypatch):
    capture = timed_capture(tmp_path, monkeypatch, [
        ("frame:0    pts:1500000 pts_time:1.5", 1),
        ("frame:1    pts:-40000  pts_time:-0.04", 2),
        ("frame:2    pts:360000000000 pts_time:360000", 3)])
    seen = []
    for _ in range(3):
        image, time_s = capture.read()
        seen.append((int(image[0, 0, 0]), time_s))
    assert seen == [(1, 1.5), (2, -0.04), (3, 360000.0)]
    times = capture._times
    capture.close()
    with pytest.raises(OSError):
        os.fstat(times)


def test_times_of_several_frames_may_arrive_together(tmp_path, monkeypatch):
    both = "frame:0    pts:100000  pts_time:0.1\nk=1\nframe:1    pts:200000  pts_time:0.2"
    capture = timed_capture(tmp_path, monkeypatch, [(both, 1), ("", 2)])
    seen = []
    for _ in range(2):
        seen.append(capture.read().time_s)
    capture.close()
    assert seen == [0.1, 0.2]


@pytest.mark.parametrize("line", [
    "frame:0    pts:NOPTS   pts_time:NOPTS",
    "",
])
def test_a_missing_time_is_no_time(tmp_path, monkeypatch, line):
    capture = timed_capture(tmp_path, monkeypatch, [(line, 7)])
    image, time_s = capture.read()
    assert image[0, 0, 0] == 7 and time_s is None
    capture.close()


def open_source(monkeypatch, url="rtsp://admin:s3cret@cam/1", read_timeout_s=30.0):
    """`capture_factory` with pictures of 2x1 pixels."""
    real = module.FfmpegCapture
    monkeypatch.setattr(module, "FfmpegCapture",
                        lambda *args, **kwargs: real(*args, **kwargs,
                                                     read_timeout_s=read_timeout_s))
    return module.capture_factory(SimpleNamespace(
        stream_id="cam", uri=url, width=2, height=1, fps=10))


def test_picture_that_was_waited_for_is_the_first_one_read(tmp_path, monkeypatch):
    timed_capture(tmp_path, monkeypatch, [
        ("frame:0    pts:100000 pts_time:0.1", 1),
        ("frame:1    pts:200000 pts_time:0.2", 2)]).close()
    capture = open_source(monkeypatch)
    seen = []
    for _ in range(2):
        image, time_s = capture.read()
        seen.append((int(image[0, 0, 0]), time_s))
    capture.close()
    assert seen == [(1, 0.1), (2, 0.2)]


@pytest.mark.parametrize("keyframe", [CUT, CUT + b"x" * 3_000_000], ids=["small", "large"])
def test_joining_inside_a_keyframe_connects_again(tmp_path, monkeypatch, keyframe):
    """The decoder reports no error, but every picture up to the next keyframe is bad."""
    timed_capture(tmp_path, monkeypatch, [("frame:0    pts:100000 pts_time:0.1", 1)],
                  keyframe).close()
    with pytest.raises(module.SourceError, match="in the middle of a keyframe") as error:
        open_source(monkeypatch)
    assert "s3cret" not in str(error.value)


@pytest.mark.parametrize("keyframe", [
    WHOLE, WHOLE + b"x" * 3_000_000,            # more than fits in the pipe
    H265, H265 + b"\0\0\1", b"no start code"],
    ids=["small", "large", "h265", "cut-at-a-start-code", "no-start-code"])
def test_whole_keyframe_is_accepted_at_once(tmp_path, monkeypatch, keyframe):
    timed_capture(tmp_path, monkeypatch, [("frame:0    pts:100000 pts_time:0.1", 1)],
                  keyframe).close()
    started = time.monotonic()
    capture = open_source(monkeypatch)
    assert capture._keyframe_seen.is_set() and time.monotonic() - started < 0.9
    assert capture.read().image[0, 0, 0] == 1
    capture.close()


def test_no_keyframe_is_a_reason_not_a_picture(tmp_path, monkeypatch):
    fake_ffmpeg(tmp_path, monkeypatch, "#!/bin/sh\nexec sleep 60\n")
    with pytest.raises(module.SourceError) as error:
        open_source(monkeypatch, read_timeout_s=0.2)
    assert "cam: no keyframe in 0.2 s" in str(error.value)
    assert "s3cret" not in str(error.value)


def test_stream_that_cannot_be_opened_is_another_reason(tmp_path, monkeypatch):
    fake_ffmpeg(tmp_path, monkeypatch, "#!/bin/sh\nexit 1\n")
    with pytest.raises(module.SourceError, match="could not be opened"):
        open_source(monkeypatch)


def test_picture_size_change_ends_the_connection(tmp_path, monkeypatch):
    """ffmpeg rebuilds its filters then, and counts pictures from 0 again."""
    capture = timed_capture(tmp_path, monkeypatch, [
        ("frame:0    pts:100000  pts_time:0.1", 1),
        ("frame:1    pts:200000  pts_time:0.2", 2),
        ("frame:0    pts:300000  pts_time:0.3", 3),
        ("frame:1    pts:400000  pts_time:0.4", 4)])
    assert [capture.read().time_s for _ in range(2)] == [0.1, 0.2]
    with pytest.raises(module.SourceError, match="picture size or format changed"):
        capture.read()
    capture.close()


def test_source_connects_again_after_a_picture_size_change(tmp_path, monkeypatch):
    """On the new connection late pictures are noticed again."""
    from core_inspection import sources
    timed_capture(tmp_path, monkeypatch, [
        ("frame:0    pts:100000  pts_time:0.1", 1),
        ("frame:0    pts:200000  pts_time:0.2", 2)]).close()
    opened = []

    def factory(spec):
        opened.append(module.capture_factory(spec))
        return opened[-1]

    source = sources.FrameSource(
        sources.SourceSpec("cam", "rtsp://cam/1", "rtsp", width=2, height=1, fps=10),
        capture_factory=factory, reconnect_backoff_s=0.01)
    seen = []
    source._offer = lambda frame, meta: seen.append(int(frame[0, 0, 0]))
    source.start()
    deadline = time.monotonic() + 20
    while len(opened) < 3 and time.monotonic() < deadline:
        time.sleep(0.02)
    source.stop()
    assert len(opened) >= 3 and source.reconnects >= 2
    assert set(seen) == {1}                 # nothing after the change was judged


def test_password_is_removed_from_what_ffmpeg_writes(tmp_path, monkeypatch, caplog):
    url = "rtsp://admin:s3/cr@et@cam/1"
    fake_ffmpeg(tmp_path, monkeypatch,
                '#!/bin/sh\nfor a; do case "$a" in rtsp:*) u=$a;; esac; done\n'
                'echo "$u: Server returned 404 Not Found" >&2\n'
                'echo "[tcp @ 0x1] Connection to ${u}?x failed" >&2\nexit 1\n')
    with caplog.at_level("INFO"), pytest.raises(module.SourceError):
        open_source(monkeypatch, url)
    deadline = time.monotonic() + 5
    while "0x1" not in caplog.text and time.monotonic() < deadline:
        time.sleep(0.01)
    assert "404 Not Found" in caplog.text and "0x1" in caplog.text
    for secret in ("admin", "s3", "cr@et"):
        assert secret not in caplog.text


def test_password_of_the_camera_is_not_logged(monkeypatch, caplog):
    monkeypatch.setattr(module.subprocess, "Popen", lambda *_args, **_kwargs: FakeProcess())
    with caplog.at_level("INFO"):
        module.FfmpegCapture("rtsp://admin:s3cret@cam/1")
    assert "cam/1" in caplog.text and "s3cret" not in caplog.text


def test_local_files_are_read_without_pyav(tmp_path):
    cv2 = pytest.importorskip("cv2")
    clip = str(tmp_path / "clip.avi")
    writer = cv2.VideoWriter(clip, cv2.VideoWriter_fourcc(*"MJPG"), 10, (64, 48))
    for _ in range(3):
        writer.write(np.full((48, 64, 3), 120, np.uint8))
    writer.release()
    capture = module.capture_factory(SimpleNamespace(stream_id="cam", uri=clip))
    assert [capture.read().image.shape for _ in range(3)] == [(48, 64, 3)] * 3
    assert capture.read() is None
    capture.close()
    with pytest.raises(module.SourceError, match="cannot be opened"):
        module.capture_factory(SimpleNamespace(stream_id="cam", uri=str(tmp_path / "no.avi")))
