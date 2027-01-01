import importlib.util
import math
import os
import sys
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


def test_device_ffmpeg_command_omits_unsupported_timeout_and_inherits_stderr(monkeypatch):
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
    assert calls["kwargs"]["stderr"] is None
    assert not capture.isOpened()
    capture.release()
    assert proc.killed


def test_read_collects_a_full_frame_and_release_closes_pipe(monkeypatch):
    # The fake pipe has no file descriptor to wait on; it always has data.
    monkeypatch.setattr(module, "select",
                        SimpleNamespace(select=lambda r, w, x, timeout: (r, w, x)))
    raw = bytes(range(6))
    proc = FakeProcess(raw)
    monkeypatch.setattr(module.subprocess, "Popen", lambda *_args, **_kwargs: proc)
    capture = module.FfmpegCapture("rtsp://camera/live/1", width=2, height=1)

    ok, frame = capture.read()
    assert ok
    np.testing.assert_array_equal(frame, np.frombuffer(raw, dtype=np.uint8).reshape(1, 2, 3))
    capture.release()
    assert proc.killed
    assert proc.wait_timeout == 5
    assert proc.stdout.closed


@pytest.mark.parametrize("url, options", [
    (module.DEFAULT_SUB_STREAM, []),
    ("rtsp://cam/1", ["-analyzeduration", "1000000"]),
])
def test_every_stream_starts_at_a_keyframe(monkeypatch, url, options):
    calls = []
    monkeypatch.setattr(module.subprocess, "Popen",
                        lambda cmd, **kwargs: calls.append((cmd, kwargs)) or FakeProcess())
    module.FfmpegCapture(url, fps=10).release()
    [(cmd, kwargs)] = calls
    before, after = cmd[:cmd.index("-i")], cmd[cmd.index("-i"):]
    # Input options only count before -i.
    assert before == ["ffmpeg", "-loglevel", "error", "-rtsp_transport", "tcp", *options,
                      "-thread_type", "slice"]     # no frames held back
    assert after[after.index("-vsync") + 1] == "passthrough"
    filters = after[after.index("-vf") + 1]
    # Nothing before the first keyframe, however long that takes.
    assert filters.startswith(FFMPEG_FROM_KEYFRAME + ",settb=1/1000000,select=")
    assert "fps=" not in filters                    # it would repeat pictures
    [writer] = kwargs["pass_fds"]
    assert filters.endswith(f"file=pipe\\\\:{writer}")


FAKE_FFMPEG = """#!{python}
import re, os, sys
writer = int(re.search(r"pipe\\\\\\\\:(\\d+)", " ".join(sys.argv))[1])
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


def timed_capture(tmp_path, monkeypatch, frames):
    """A real child process that writes times and pictures like ffmpeg does."""
    fake_ffmpeg(tmp_path, monkeypatch,
                FAKE_FFMPEG.format(python=sys.executable, frames=frames))
    return module.FfmpegCapture("rtsp://cam/1", width=2, height=1, fps=10)


def test_every_frame_comes_with_its_own_time(tmp_path, monkeypatch):
    capture = timed_capture(tmp_path, monkeypatch, [
        ("frame:0    pts:1500000 pts_time:1.5", 1),
        ("frame:1    pts:-40000  pts_time:-0.04", 2),
        ("frame:2    pts:360000000000 pts_time:360000", 3)])
    seen = []
    for _ in range(3):
        ok, frame = capture.read()
        seen.append((ok, int(frame[0, 0, 0]), capture.get(0)))
    assert seen == [(True, 1, 1500.0), (True, 2, -40.0), (True, 3, 360000000.0)]
    times = capture._times
    capture.release()
    with pytest.raises(OSError):
        os.fstat(times)


def test_times_of_several_frames_may_arrive_together(tmp_path, monkeypatch):
    both = "frame:0    pts:100000  pts_time:0.1\nk=1\nframe:1    pts:200000  pts_time:0.2"
    capture = timed_capture(tmp_path, monkeypatch, [(both, 1), ("", 2)])
    seen = []
    for _ in range(2):
        capture.read()
        seen.append(capture.get(0))
    capture.release()
    assert seen == [100.0, 200.0]


@pytest.mark.parametrize("line", [
    "frame:0    pts:NOPTS   pts_time:NOPTS",
    "frame:5    pts:100000  pts_time:0.1",        # belongs to another picture
    "",
])
def test_a_time_that_is_missing_or_not_of_this_frame_is_no_time(tmp_path, monkeypatch, line):
    capture = timed_capture(tmp_path, monkeypatch, [(line, 7)])
    ok, frame = capture.read()
    assert ok and frame[0, 0, 0] == 7
    assert math.isnan(capture.get(0))
    capture.release()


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
        ("frame:1    pts:200000 pts_time:0.2", 2)]).release()
    capture = open_source(monkeypatch)
    seen = []
    for _ in range(2):
        ok, frame = capture.read()
        seen.append((ok, int(frame[0, 0, 0]), capture.get(0)))
    capture.release()
    assert seen == [(True, 1, 100.0), (True, 2, 200.0)]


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


def test_password_of_the_camera_is_not_logged(monkeypatch, caplog):
    monkeypatch.setattr(module.subprocess, "Popen", lambda *_args, **_kwargs: FakeProcess())
    with caplog.at_level("INFO"):
        module.FfmpegCapture("rtsp://admin:s3cret@cam/1")
    assert "cam/1" in caplog.text and "s3cret" not in caplog.text
