"""A PLC must never read an old verdict as a current one.

Coils are sampled through a real Modbus TCP client. Only the camera and the
NPU are replaced.
"""
import json
from pathlib import Path
import socket
import sys
import threading
import time

import numpy as np
from pymodbus.client import ModbusTcpClient
import pytest


APP_DIR = Path(__file__).parents[1]
sys.path.insert(0, str(APP_DIR))
try:
    from core_inspection import sources
    from core_inspection.app import InspectionApp
    from core_inspection.config import apply_defaults
    from core_inspection.modbus_map import HR_COUNT
    from core_inspection.modbus_server import ModbusService
    from core_inspection.rules import Verdict
    from core_inspection.sources import FrameSource, SourceSpec
finally:
    sys.path.remove(str(APP_DIR))

OK = Verdict("OK", "", ())
STALE_S = 0.4
HR_VALID = 12


def connect(service):
    port = service._server.transport.sockets[0].getsockname()[1]
    client = ModbusTcpClient("127.0.0.1", port=port, timeout=2, retries=0)
    assert client.connect()
    return client


def coils(client):
    response = client.read_coils(0, count=2)
    assert not response.isError()
    return [int(bit) for bit in response.bits[:2]]


def valid(client):
    return client.read_holding_registers(HR_VALID, count=1).registers[0]


def wait_for(check, timeout=8.0):
    deadline = time.monotonic() + timeout
    while not check():
        assert time.monotonic() < deadline, "condition not reached"
        time.sleep(0.01)


@pytest.fixture
def service():
    instance = ModbusService({"enabled": True, "bind": "127.0.0.1", "port": 0,
                              "stale_frame_s": STALE_S, "heartbeat_interval_s": 0.1})
    instance.start()
    try:
        yield instance
    finally:
        instance.stop()


def test_coils_clear_without_new_verdicts_while_the_heartbeat_runs(service):
    with connect(service) as client:
        assert valid(client) == 0
        service.apply_verdict(OK)
        assert coils(client) == [0, 1]
        assert valid(client) == 1
        before = client.read_holding_registers(0, count=HR_COUNT).registers
        wait_for(lambda: coils(client) == [0, 0])
        assert valid(client) == 0
        wait_for(lambda: client.read_holding_registers(6, count=2).registers != before[6:8])
        after = client.read_holding_registers(0, count=HR_COUNT).registers
        # HR 0-11 keep the last verdict, as before.
        assert after[:6] + after[8:] == before[:6] + before[8:]
        service.apply_verdict(OK)
        assert coils(client) == [0, 1] and valid(client) == 1


def test_default_limit_is_five_seconds():
    config = {"sources": [{"stream_id": "a", "uri": "x.mp4"}], "model": {"path": "m"},
              "classes": ["a"], "modbus": {"enabled": True}}
    assert apply_defaults(config)["modbus"]["stale_frame_s"] == 5.0


@pytest.mark.parametrize("write", [
    lambda c: c.write_coil(1, True),
    lambda c: c.write_coils(0, [False, True]),
    lambda c: c.write_register(HR_VALID, 1),
    lambda c: c.write_registers(0, [9, 9]),
    lambda c: c.mask_write_register(address=1, and_mask=0, or_mask=9),
    lambda c: c.readwrite_registers(read_address=0, read_count=1, address=1, values=[9]),
])
def test_clients_cannot_change_the_result(service, write):
    with connect(service) as client:
        assert write(client).isError()
        assert coils(client) == [0, 0]
        assert client.read_holding_registers(0, count=6).registers == [0] * 6
        assert valid(client) == 0
        service.apply_verdict(OK)         # The app itself can still write.
        assert coils(client) == [0, 1]


class Camera:
    """Live source: frames flow until `stalled`; `lost` ends the connection."""

    def __init__(self):
        self.stalled = threading.Event()
        self.lost = threading.Event()
        self.opened = 0

    def factory(self, spec):
        if self.lost.is_set():
            raise sources.SourceError("camera offline")
        self.opened += 1
        return self

    def read(self):
        time.sleep(0.01)
        while self.stalled.is_set() and not self.lost.is_set():
            time.sleep(0.01)
        if self.lost.is_set():
            return False, None
        return True, np.zeros((32, 32, 3), np.uint8)

    def release(self):
        pass


class Detector:
    accelerator = "rknn"

    def __init__(self):
        self.hang = threading.Event()
        self.hanging = threading.Event()
        self.failing = False

    def warmup(self):
        pass

    def detect(self, frame):
        if self.failing:
            raise RuntimeError("controlled inference failure")
        while self.hang.is_set():
            self.hanging.set()
            time.sleep(0.01)
        return []

    def close(self):
        pass


@pytest.fixture
def running(monkeypatch):
    config = {
        "sources": [{"stream_id": "cam", "uri": "rtsp://x/y", "kind": "rtsp"}],
        "model": {"path": "m.rknn", "accelerator": "rknn", "input_size": [32, 32]},
        "classes": ["spur"],
        "modbus": {"enabled": True, "bind": "127.0.0.1", "port": 0,
                   "heartbeat_interval_s": 0.1, "stale_frame_s": STALE_S},
        "web": {"enabled": False},
    }
    camera, detector = Camera(), Detector()
    app = InspectionApp(apply_defaults(config), detector=detector,
                        capture_factory=camera.factory)
    errors = []

    def run():
        try:
            app.run()
        except RuntimeError as exc:
            errors.append(exc)

    thread = threading.Thread(target=run, daemon=True)
    thread.start()
    wait_for(lambda: app.modbus.store is not None)
    client = connect(app.modbus)
    wait_for(lambda: coils(client) == [0, 1])
    try:
        yield app, camera, detector, client, thread, errors
    finally:
        camera.lost.set()
        detector.hang.clear()
        app.request_stop()
        thread.join(15)
        client.close()
        assert not thread.is_alive()


def test_stalled_stream_clears_and_recovers(running):
    app, camera, _, client, thread, _ = running
    camera.stalled.set()
    wait_for(lambda: coils(client) == [0, 0])
    assert app.health()["status"] == "degraded"
    camera.stalled.clear()
    wait_for(lambda: coils(client) == [0, 1])
    assert app.health()["status"] == "ok"


def test_lost_stream_clears_reconnects_and_recovers(running):
    app, camera, _, client, thread, _ = running
    camera.lost.set()
    wait_for(lambda: coils(client) == [0, 0])
    wait_for(lambda: app.sources[0].stats()["state"] == "reconnecting")
    time.sleep(0.5)
    assert thread.is_alive() and coils(client) == [0, 0]
    camera.lost.clear()
    wait_for(lambda: coils(client) == [0, 1])
    assert camera.opened >= 2


def test_hung_inference_clears_and_its_late_result_is_dropped(running):
    app, _, detector, client, _, _ = running
    detector.hang.set()
    assert detector.hanging.wait(5)
    wait_for(lambda: coils(client) == [0, 0])
    frames = app.frames_processed

    time.sleep(STALE_S)
    assert app.frames_processed == frames
    dropped = app.stale_frames_dropped
    detector.hang.clear()
    wait_for(lambda: coils(client) == [0, 1])
    assert app.stale_frames_dropped == dropped + 1


def test_failed_inference_clears_before_the_slow_shutdown(running, monkeypatch):
    app, _, detector, client, thread, errors = running
    seen = []
    stop = app.sources[0].stop
    monkeypatch.setattr(app.sources[0], "stop",
                        lambda: (seen.append(coils(client)), stop()))
    detector.failing = True
    thread.join(10)
    assert not thread.is_alive()
    assert seen == [[0, 0]]
    assert "controlled inference failure" in str(errors[0])


def test_stopping_clears_before_the_slow_shutdown(running, monkeypatch):
    app, _, _, client, thread, _ = running
    seen = []
    stop = app.sources[0].stop

    def slow_stop():
        app.modbus.apply_verdict(OK)      # A late verdict must not come back.
        seen.append(coils(client))
        stop()

    monkeypatch.setattr(app.sources[0], "stop", slow_stop)
    app.request_stop()
    thread.join(10)
    assert seen == [[0, 0]]


def test_no_result_is_written_after_a_stop_request(running):
    app, _, detector, client, thread, _ = running
    written = []
    detector.hang.set()
    assert detector.hanging.wait(5)
    app.modbus.apply_verdict = lambda *args, **kwargs: written.append(args)
    app.request_stop()
    detector.hang.clear()
    thread.join(10)
    assert not thread.is_alive() and written == []


def test_validity_counts_from_the_picture_not_from_the_write(service):
    with connect(service) as client:
        service.apply_verdict(OK, captured_mono=time.monotonic() - STALE_S * 2)
        wait_for(lambda: coils(client) == [0, 0], timeout=STALE_S)


def test_result_that_expires_in_post_processing_is_dropped(running, monkeypatch):
    app, _, _, client, _, _ = running
    module = sys.modules[InspectionApp.__module__]
    original = module.inspect

    def slow(*args):
        time.sleep(STALE_S * 1.5)
        return original(*args)

    monkeypatch.setattr(module, "inspect", slow)
    dropped = app.stale_frames_dropped
    wait_for(lambda: app.stale_frames_dropped >= dropped + 2)
    assert coils(client) == [0, 0]


def test_heartbeat_keeps_its_interval():
    service = ModbusService({"enabled": True, "bind": "127.0.0.1", "port": 0,
                             "heartbeat_interval_s": 0.3})
    service.start()
    beats = []
    beat = service.store.beat
    service.store.beat = lambda: (beats.append(time.monotonic()), beat())
    try:
        wait_for(lambda: len(beats) >= 6)
    finally:
        service.stop()
    assert (beats[5] - beats[0]) / 5 < 0.4


def test_silent_connection_ends_the_read_so_the_source_reconnects(monkeypatch):
    import importlib.util
    import subprocess

    spec = importlib.util.spec_from_file_location("rtsp_silent", APP_DIR / "rtsp_source.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    popen = subprocess.Popen
    monkeypatch.setattr(module.subprocess, "Popen",
                        lambda cmd, **kw: popen(["sleep", "60"], **kw))
    capture = module.FfmpegCapture("rtsp://x/y", read_timeout_s=0.2)
    started = time.monotonic()
    assert capture.read() == (False, None)
    assert capture.read() == (False, None)
    assert time.monotonic() - started < 5
    capture.release()


def judged_frames(*connections, **options):
    """Read each connection's [(delay, value), ...] and return the frames kept."""
    connections = list(connections)
    released = []

    class Capture:
        def __init__(self, steps):
            self.steps = iter(steps)

        def read(self):
            step = next(self.steps, None)
            if step is None:
                if not connections:
                    source._stop.set()
                return False, None
            time.sleep(step[0])
            return True, np.full((4, 4, 3), step[1], np.uint8)

        def release(self):
            released.append(self)

    def reopen(spec):
        if not connections:
            source._stop.set()
            raise sources.SourceError("no more connections")
        return Capture(connections.pop(0))

    source = FrameSource(SourceSpec("cam", "rtsp://x/y", "rtsp", fps=10),
                         capture_factory=reopen, max_read_failures=1,
                         reconnect_s=0.01, **{"stall_s": 0.3, **options})
    kept = []
    source._offer = lambda frame, meta: kept.append(int(frame[0, 0, 0]))
    source._run()
    return kept, source, released


OLD = 99


def test_old_frames_after_a_stall_are_dropped_with_their_connection():
    """The old connection still holds pictures from before the stall, at any speed."""
    kept, source, released = judged_frames(
        [(0, 1), (0.5, OLD)] + [(0.08, OLD)] * 50, [(0, 2), (0, 3)])
    assert kept == [1, 2, 3]
    assert len(released) == 2


def test_slow_first_frame_skips_twice_the_wait_on_every_connection():
    """Held-up pictures are never judged, however often the camera is slow."""
    slow = [(0.9, OLD), (0, OLD), (0.3, OLD), (0.3, OLD)]      # skip until 2.7
    kept, source, released = judged_frames(
        slow, slow, slow + [(0.3, 1)] * 5, stall_s=0.8)
    assert kept and set(kept) == {1}
    assert len(released) == 3 and source.frames_dropped >= 12


def test_time_spent_opening_the_connection_counts_as_waiting(monkeypatch):
    class Capture:
        frames = iter([OLD, OLD])

        def read(self):
            value = next(self.frames, None)
            return value is not None, np.full((4, 4, 3), value or 0, np.uint8)

        def release(self):
            source._stop.set()

    def slow_open(spec):
        time.sleep(0.4)
        return Capture()

    source = FrameSource(SourceSpec("cam", "rtsp://x/y", "rtsp"), stall_s=0.3,
                         capture_factory=slow_open, max_read_failures=1)
    source._run()
    assert source.frames_captured == 0 and source.frames_dropped == 2


def test_prompt_first_frame_is_judged_at_once():
    kept, source, _ = judged_frames([(0.1, 1), (0, 2)])
    assert kept == [1, 2] and source.frames_dropped == 0


@pytest.mark.parametrize("fps", [0.2, 0.5, 10])
def test_stall_limit_does_not_grow_with_a_low_frame_rate(fps):
    config = {"sources": [{"stream_id": "cam", "uri": "rtsp://x/y", "fps": fps}],
              "modbus": {"stale_frame_s": 5.0}}
    assert sources.build_sources(config)[0]._stall_s == 5.0


def test_occupied_port_stops_the_app_instead_of_reporting_ok():
    with socket.socket() as busy:
        busy.bind(("127.0.0.1", 0))
        busy.listen()
        config = apply_defaults({
            "sources": [{"stream_id": "cam", "uri": "rtsp://x/y", "kind": "rtsp"}],
            "model": {"path": "m.rknn", "accelerator": "rknn", "input_size": [32, 32]}, "classes": ["spur"],
            "modbus": {"enabled": True, "bind": "127.0.0.1",
                       "port": busy.getsockname()[1]},
            "web": {"enabled": False}})
        app = InspectionApp(config, detector=Detector(),
                            capture_factory=Camera().factory)
        with pytest.raises(RuntimeError, match="Modbus server failed to start"):
            app.run(duration_s=2)


def test_config_schema_accepts_the_limit():
    schema = json.loads((APP_DIR / "contracts/config.schema.json").read_text())
    limit = schema["properties"]["modbus"]["properties"]["stale_frame_s"]
    assert limit["default"] == 5.0
