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


def test_command_for_the_own_stream_is_what_it_always_was(monkeypatch):
    calls = []
    monkeypatch.setattr(module.subprocess, "Popen",
                        lambda cmd, **kwargs: calls.append((cmd, kwargs)) or FakeProcess())
    capture = module.FfmpegCapture(module.DEFAULT_SUB_STREAM, fps=10)
    [(cmd, kwargs)] = calls
    assert cmd == ["ffmpeg", "-loglevel", "error", "-rtsp_transport", "tcp",
                   "-i", "rtsp://127.0.0.1:5554/live/1", "-an",
                   "-vf", "fps=10,scale=640:480", "-f", "rawvideo", "-pix_fmt", "bgr24", "-"]
    assert "pass_fds" not in kwargs
    assert math.isnan(capture.get(0))


def test_command_for_an_external_camera(monkeypatch):
    calls = []
    monkeypatch.setattr(module.subprocess, "Popen",
                        lambda cmd, **kwargs: calls.append((cmd, kwargs)) or FakeProcess())
    module.FfmpegCapture("rtsp://cam/1", fps=10, timestamps=True).release()
    [(cmd, kwargs)] = calls
    before, after = cmd[:cmd.index("-i")], cmd[cmd.index("-i"):]
    # Input options only count before -i: short probing, and no frames held back.
    assert before[before.index("-analyzeduration") + 1] == "1000000"
    assert before[before.index("-thread_type") + 1] == "slice"
    assert after[after.index("-vsync") + 1] == "passthrough"
    first, *rest = after[after.index("-vf") + 1].split(",select=")
    assert first == "settb=1/1000000" and len(rest) == 2
    assert "+key+" in rest[0]                       # starts at a keyframe
    assert "fps=" not in cmd[cmd.index("-vf") + 1]   # it would repeat pictures
    [writer] = kwargs["pass_fds"]
    assert rest[1].endswith(f"file=pipe\\\\:{writer}")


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


def timed_capture(tmp_path, monkeypatch, frames):
    """A real child process that writes times and pictures like ffmpeg does."""
    fake = tmp_path / "ffmpeg"
    fake.write_text(FAKE_FFMPEG.format(python=sys.executable, frames=frames))
    fake.chmod(0o755)
    monkeypatch.setenv("PATH", f"{tmp_path}{os.pathsep}{os.environ['PATH']}")
    return module.FfmpegCapture("rtsp://cam/1", width=2, height=1, fps=10, timestamps=True)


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


def test_password_of_the_camera_is_not_logged(monkeypatch, caplog):
    monkeypatch.setattr(module.subprocess, "Popen", lambda *_args, **_kwargs: FakeProcess())
    with caplog.at_level("INFO"):
        module.FfmpegCapture("rtsp://admin:s3cret@cam/1")
    assert "cam/1" in caplog.text and "s3cret" not in caplog.text
