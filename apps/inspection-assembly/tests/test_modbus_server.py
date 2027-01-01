"""Exercise the shipped PyModbus API over TCP, including address zero."""
import asyncio
import errno
import importlib.util
import json
from pathlib import Path
import socket
import sys
import threading
import time

import numpy as np
import pymodbus
from pymodbus.client import ModbusTcpClient
import pytest


APP_DIR = Path(__file__).parents[1]
sys.path.insert(0, str(APP_DIR))
try:
    from core_inspection.modbus_map import HR_COUNT, ModbusFrame
    from core_inspection import modbus_server
    from core_inspection.modbus_server import IN_USE, NOT_AVAILABLE, ModbusService
    from core_inspection.rules import Verdict
finally:
    sys.path.remove(str(APP_DIR))

OK, NG = Verdict("OK", "", ()), Verdict("NG", "", ())


@pytest.fixture
def service():
    instance = ModbusService({"enabled": True, "bind": "127.0.0.1", "port": 0,
                              "unit_id": 7, "heartbeat_interval_s": 3600})
    instance.start()
    try:
        yield instance
    finally:
        instance.stop()


def connect(service):
    port = service._server.transport.sockets[0].getsockname()[1]
    client = ModbusTcpClient("127.0.0.1", port=port, timeout=1, retries=0)
    assert client.connect()
    return client


def test_regressions_use_the_packaged_pymodbus_version():
    manifest = json.loads((APP_DIR / "manifest.json").read_text())
    wheel = next(w for w in manifest["python"]["wheels"] if w["name"] == "pymodbus")
    assert pymodbus.__version__ == wheel["version"]


def test_disabled_service_does_not_open_a_server():
    service = ModbusService({"enabled": False})
    service.start()
    assert service.apply_verdict(None) is None
    service.stop()
    assert service.status() == {"enabled": False}
    assert service._server_thread is None


def test_verdict_registers_and_coils_reach_tcp_client(service):
    registers = (5, 2, 1234, 2345, 3456, 4567, 0x1234, 0x5678, 3, 4, 1234, 2)
    with connect(service) as client:
        service.store.apply(ModbusFrame(registers, (True, False)))
        result = client.read_holding_registers(0, count=HR_COUNT, device_id=7)
        assert not result.isError()
        assert result.registers == list(registers)
        coils = client.read_coils(0, count=2, device_id=7)
        assert not coils.isError()
        assert coils.bits[:2] == [True, False]

        # Subsequent OK verdict replaces the live store, not only SimData's
        # initialization values. Holding and coil address spaces stay separate.
        service.store.apply(ModbusFrame((0,) * HR_COUNT, (False, True)))
        assert client.read_holding_registers(0, count=HR_COUNT, device_id=7).registers == [0] * HR_COUNT
        assert client.read_coils(0, count=2, device_id=7).bits[:2] == [False, True]
        assert client.read_coils(1, count=1, device_id=7).bits[0] is True
        assert client.read_holding_registers(0, count=1, device_id=8).isError()

    status = service.status()
    assert status["running"] is True
    assert status["writes"] == 2
    assert status["holding_registers"] == [0] * HR_COUNT
    assert status["coils"] == [0, 1]
    assert status["error"] is None


def test_heartbeat_updates_only_its_two_registers(service):
    registers = tuple(range(100, 100 + HR_COUNT))
    service.store.apply(ModbusFrame(registers, (True, False)))
    assert service.store.beat(0x1234ABCD) == (0x1234, 0xABCD)
    expected = list(registers)
    expected[6:8] = [0x1234, 0xABCD]
    with connect(service) as client:
        assert client.read_holding_registers(0, count=HR_COUNT, device_id=7).registers == expected
        assert client.read_coils(0, count=2, device_id=7).bits[:2] == [True, False]
    assert service.store.writes == 1


def test_background_heartbeat_and_restart_release_threads_and_port():
    service = ModbusService({"enabled": True, "bind": "127.0.0.1", "port": 0,
                             "heartbeat_interval_s": 0.01})
    for _ in range(2):
        service.start()
        try:
            port = service._server.transport.sockets[0].getsockname()[1]
            deadline = time.monotonic() + 2
            while service.store.read_holding(6, 2) == [0, 0]:
                assert time.monotonic() < deadline, service.status()
                time.sleep(0.01)
            hi, lo = service.store.read_holding(6, 2)
            assert abs(((hi << 16) | lo) - int(time.time())) <= 2
        finally:
            service.stop()
        assert not service._server_thread.is_alive()
        assert not service._beat_thread.is_alive()
        assert service.status()["running"] is False
        with socket.socket() as sock:
            sock.bind(("127.0.0.1", port))
        service.port = port
    service.stop()  # Repeated stop is harmless.


def test_stopping_another_service_does_not_stop_this_server(service):
    other = ModbusService({"enabled": True, "bind": "127.0.0.1", "port": 0})
    other.start()
    other.stop()
    with connect(service) as client:
        assert not client.read_holding_registers(0, count=HR_COUNT, device_id=7).isError()


def test_waits_for_a_port_that_another_app_uses(monkeypatch):
    """The PLC reads the other app until that one stops. Then this app takes over by itself."""
    monkeypatch.setattr(modbus_server, "PORT_RETRY_S", 0.05)
    other = ModbusService({"enabled": True, "bind": "127.0.0.1", "port": 0, "unit_id": 7})
    other.start()
    port = other._server.transport.sockets[0].getsockname()[1]
    service = ModbusService({"enabled": True, "bind": "127.0.0.1", "port": port, "unit_id": 7})
    try:
        other.apply_verdict(OK)
        service.start()                         # does not fail
        assert service.apply_verdict(NG) is None
        status = service.status()
        assert status["problem"] == IN_USE and not status["running"] and status["error"] is None
        with ModbusTcpClient("127.0.0.1", port=port) as client:
            assert client.read_coils(0, count=2, device_id=7).bits[:2] == [False, True]
        other.stop()
        deadline = time.monotonic() + 5
        while service.status()["problem"]:
            assert time.monotonic() < deadline
            time.sleep(0.02)
        with ModbusTcpClient("127.0.0.1", port=port) as client:
            # Nothing of the other app is left, and nothing old of this one.
            assert client.read_coils(0, count=2, device_id=7).bits[:2] == [False, False]
            service.apply_verdict(NG)
            assert client.read_coils(0, count=2, device_id=7).bits[:2] == [True, False]
    finally:
        other.stop()
        service.stop()
    assert not service._server_thread.is_alive() and not service._beat_thread.is_alive()


def test_two_apps_that_start_together_never_share_the_port(monkeypatch):
    monkeypatch.setattr(modbus_server, "PORT_RETRY_S", 0.05)
    for _ in range(10):
        with socket.socket() as free:
            free.bind(("127.0.0.1", 0))
            port = free.getsockname()[1]
        both = [ModbusService({"enabled": True, "bind": "127.0.0.1", "port": port})
                for _ in range(2)]
        starts = [threading.Thread(target=one.start) for one in both]
        for start in starts:
            start.start()
        for start in starts:
            start.join()
        try:
            assert sorted(one.status()["problem"] for one in both) == ["", IN_USE]
        finally:
            for one in both:
                one.stop()


def test_stopping_while_the_port_is_in_use_leaves_no_threads():
    with socket.socket() as occupied:
        occupied.bind(("127.0.0.1", 0))
        occupied.listen()
        service = ModbusService({"enabled": True, "bind": "127.0.0.1",
                                 "port": occupied.getsockname()[1]})
        service.start()
        assert service.status()["problem"] == IN_USE
        service.stop()
    assert not service._server_thread.is_alive() and not service._beat_thread.is_alive()


def until(condition):
    deadline = time.monotonic() + 5
    while not condition():
        assert time.monotonic() < deadline
        time.sleep(0.01)


def served(service):
    """Port 0 gets another number at every start, so ask for the current one."""
    return service.status()["running"] and service.status()["problem"] == ""


@pytest.fixture
def binds(monkeypatch):
    """Errors for the next attempts to bind, as if another app had the port at that very moment."""
    monkeypatch.setattr(modbus_server, "PORT_RETRY_S", 0.03)
    errors = []
    real = asyncio.base_events.BaseEventLoop.create_server

    async def create_server(loop, *args, **kwargs):
        if errors:
            raise errors.pop(0)
        return await real(loop, *args, **kwargs)

    monkeypatch.setattr(asyncio.base_events.BaseEventLoop, "create_server", create_server)
    return errors


@pytest.mark.parametrize("code, problem", [
    (errno.EADDRINUSE, IN_USE), (errno.EACCES, NOT_AVAILABLE), (errno.EADDRNOTAVAIL, NOT_AVAILABLE)])
def test_every_bind_error_is_tried_again(binds, code, problem):
    """The port is free again when the app looks: that is no reason to give up, neither at the
    start nor while it waits."""
    binds += [OSError(code, "controlled")] * 4
    service = ModbusService({"enabled": True, "bind": "127.0.0.1", "port": 0})
    service.start()
    try:
        assert service.status()["problem"] == problem and service.status()["error"] is None
        until(lambda: served(service))
        assert binds == []
        service.apply_verdict(NG)
        assert service.status()["coils"] == [1, 0]
    finally:
        service.stop()


@pytest.mark.filterwarnings("ignore::pytest.PytestUnhandledThreadExceptionWarning")
@pytest.mark.parametrize("waiting", [True, False])
def test_server_thread_that_ends_is_started_again(binds, monkeypatch, waiting):
    service = ModbusService({"enabled": True, "bind": "127.0.0.1", "port": 0})
    if waiting:
        binds += [OSError(errno.EADDRINUSE, "controlled")] * 1000
    service.start()
    try:
        first = service._server_thread
        if waiting:
            monkeypatch.setattr(modbus_server.random, "uniform", lambda *_: sys.exit())
            first.join(5)
            monkeypatch.undo()
            binds.clear()
        else:
            service.apply_verdict(OK)
            service._loop.call_soon_threadsafe(sys.exit)
            first.join(5)
        assert not first.is_alive()
        until(lambda: service._server_thread is not first and served(service))
        assert service.status()["coils"] == [0, 0]      # the old verdict is gone
        service.apply_verdict(NG)
        assert service.status()["coils"] == [1, 0]
    finally:
        service.stop()


def test_server_that_closes_is_opened_again_and_verdicts_never_fail(binds):
    service = ModbusService({"enabled": True, "bind": "127.0.0.1", "port": 0})
    service.start()
    try:
        for _ in range(5):
            until(lambda: served(service))
            server = service._server
            asyncio.run_coroutine_threadsafe(server.shutdown(), service._loop)
            while service._server is server:
                service.apply_verdict(OK)
    finally:
        service.stop()


def test_other_start_problems_are_still_reported(monkeypatch):
    def broken(*_args, **_kwargs):
        raise ValueError("controlled")

    monkeypatch.setattr("pymodbus.server.ModbusTcpServer", broken)
    service = ModbusService({"enabled": True, "bind": "127.0.0.1", "port": 0})
    with pytest.raises(RuntimeError, match="Modbus server failed to start: controlled"):
        service.start()
    assert not service._server_thread.is_alive() and service._beat_thread is None


@pytest.mark.parametrize("fail_start", [False, True])
def test_inspection_app_starts_with_modbus_enabled(monkeypatch, fail_start):
    monkeypatch.syspath_prepend(str(APP_DIR))
    # Match kit.run's entry loading while keeping the real InspectionApp,
    # publisher, Modbus service and health path. Only hardware is substituted.
    spec = importlib.util.spec_from_file_location("inspection_modbus_entry", APP_DIR / "app.py")
    entry = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(entry)
    from core_inspection.app import InspectionApp
    from core_inspection.config import apply_defaults
    from core_inspection.types import Detection
    from core_inspection.video import Picture

    class Capture:
        consumed = False
        closed = False

        def read(self):
            if self.consumed:
                return None
            self.consumed = True
            return Picture(np.eye(32, dtype=np.uint8)[..., None].repeat(3, 2) * 255)

        def close(self):
            self.closed = True

    class Detector:
        accelerator = "rknn"
        closed = False

        def warmup(self):
            if fail_start:
                raise RuntimeError("controlled warmup failure")

        def detect(self, frame):
            return [Detection(3, "spur", 0.9, 0.5, 0.5, 0.2, 0.1)]

        def close(self):
            self.closed = True

    shell = entry.QualityInspectionApp()
    raw = shell.build_config()
    raw["sources"][0].update(kind="file", uri="controlled-frame", fps=0, loop=False)
    raw["web"]["enabled"] = False
    raw["model"]["onnx_sha256"] = "ab" * 32
    raw["modbus"].update(bind="127.0.0.1", port=0)
    detector = Detector()
    capture = Capture()
    app = InspectionApp(apply_defaults(raw), detector=detector,
                        capture_factory=lambda spec: capture)
    if fail_start:
        with pytest.raises(RuntimeError, match="controlled warmup failure"):
            app.run(duration_s=1)
    else:
        summary = app.run(max_frames=1, duration_s=1)
        assert summary["frames_processed"] == summary["ng_frames"] == 1
        assert summary["mqtt"]["published"] == 1
        assert summary["modbus"]["enabled"] is True
        assert summary["modbus"]["running"] is True
        assert summary["modbus"]["error"] is None
        assert summary["modbus"]["coils"] == [1, 0]
        assert summary["modbus"]["holding_registers"][:6] == [3, 1, 5000, 5000, 2000, 1000]
        assert capture.closed
        assert not app.modbus._server_thread.is_alive()
    assert detector.closed
