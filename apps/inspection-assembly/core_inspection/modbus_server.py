"""Modbus TCP server（pymodbus）。寄存器表见 contracts/MODBUS.md。

写入顺序是契约的一部分：**先原子更新 HR 0–11，再写 Coil 0/1**。
PLC 侧只要看到线圈翻转，寄存器里就已经是同一次判定的数据。
编码本身在 `modbus_map.py`（纯函数、可单测），这里只负责落盘到 datastore
和跑 TCP server。
"""
from __future__ import annotations

import asyncio
import errno
import logging
import random
import threading
import time
from concurrent.futures import CancelledError
from typing import Any

from .modbus_map import (HR_COUNT, HR_HEARTBEAT_HI, HR_VERDICT_VALID, ModbusFrame,
                         encode_heartbeat, encode_verdict)
from .dimension import DimensionResult
from .rules import Verdict

LOGGER = logging.getLogger(__name__)

FX_COILS = 1
FX_HOLDING = 3

# 检查判定是否过期的最长间隔；清零最多比 stale_frame_s 晚这么久。
STALE_CHECK_S = 0.25
# 端口绑不上或服务中断时，大约隔多久再试一次。
PORT_RETRY_S = 2.0
# `ModbusService.problem`：PLC 为什么读不到本应用。界面上原样显示。
IN_USE, NOT_AVAILABLE = "in use", "not available"


class PortError(Exception):
    """端口绑不上。pymodbus 只记日志、不说原因，所以在它绑定的地方直接取。"""

    def __init__(self, cause: OSError) -> None:
        super().__init__(str(cause))
        self.errno = cause.errno


def build_context(unit_id: int = 1, action=None):
    """PyModbus 3.15 的四个独立地址空间，协议地址从 0 开始。"""
    from pymodbus.simulator import DataType, SimData, SimDevice

    return SimDevice(
        id=unit_id,
        action=action,
        simdata=(
            [SimData(0, values=[False] * 16, datatype=DataType.BITS)],
            [SimData(0, values=[False] * 16, datatype=DataType.BITS)],
            [SimData(0, count=max(HR_COUNT, 16), datatype=DataType.REGISTERS)],
            [SimData(0, count=16, datatype=DataType.REGISTERS)],
        ),
    )


class WriteGuard:
    """客户端只读：只有运行时自己的写入放行，其余写请求返回异常响应。

    否则 PLC 或调试工具可以改写判定结果。`writing` 只在 server loop 内切换，
    期间不会让出事件循环，客户端请求不可能借到这个标志。
    """

    def __init__(self) -> None:
        self.writing = False

    async def action(self, _func_code, _start, _address, _count, _registers, values):
        if values is not None and not self.writing:
            from pymodbus.constants import ExcCodes

            return ExcCodes.ILLEGAL_FUNCTION
        return None


class ModbusStore:
    """把推理/心跳线程的同步调用交给 server 所属的 asyncio loop。"""

    def __init__(self, server, loop, guard: WriteGuard, unit_id: int = 1) -> None:
        self.guard = guard
        self.server = server
        self.loop = loop
        self.unit_id = unit_id
        self._lock = threading.Lock()
        self.writes = 0
        self.verdict_cleared = 0
        self.last_frame: ModbusFrame | None = None

    def _call(self, coroutine):
        if not self.loop.is_running():
            coroutine.close()
            raise RuntimeError("Modbus server is not running")
        future = asyncio.run_coroutine_threadsafe(coroutine, self.loop)
        try:
            return future.result(timeout=3.0)
        except Exception:
            future.cancel()
            raise

    async def _write(self, *blocks) -> None:
        # WriteGuard.action 内部不等待：几次内存更新之间不会让出事件循环，
        # TCP 请求不能插入半次判定。不能直接修改 SimData 初始化值；server
        # 启动时会复制它们，运行期必须使用 server.async_*Values。
        self.guard.writing = True
        try:
            for func_code, address, values in blocks:
                error = await self.server.async_setValues(
                    self.unit_id, func_code, address, values)
                if error is not None:
                    raise RuntimeError(f"Modbus write failed: {error}")
        finally:
            self.guard.writing = False

    def apply(self, frame: ModbusFrame) -> None:
        """先 HR 后 Coil，在 server loop 中完成一次判定更新。"""
        with self._lock:
            self._call(self._write(
                (FX_HOLDING, 0, list(frame.registers)),
                (FX_HOLDING, HR_VERDICT_VALID, [1]),
                (FX_COILS, 0, list(frame.coils))))
            self.writes += 1
            self.last_frame = frame

    def apply_verdict(self, verdict: Verdict, unix_seconds: int | None = None,
                      dimension: DimensionResult | None = None) -> ModbusFrame:
        frame = encode_verdict(verdict, int(unix_seconds if unix_seconds is not None
                                            else time.time()),
                               dimension=dimension)
        self.apply(frame)
        return frame

    def clear_verdict(self) -> None:
        """清空两个判定线圈和有效标志；HR 0–11 保留最后一次判定，心跳照常。"""
        with self._lock:
            self._call(self._write(
                (FX_COILS, 0, [False, False]),
                (FX_HOLDING, HR_VERDICT_VALID, [0])))
            self.verdict_cleared += 1

    def beat(self, unix_seconds: int | None = None) -> tuple[int, int]:
        """只刷心跳两字，不动判定字段（契约：心跳独立于判定）。"""
        hi, lo = encode_heartbeat(int(unix_seconds if unix_seconds is not None
                                      else time.time()))
        with self._lock:
            self._call(self._write((FX_HOLDING, HR_HEARTBEAT_HI, [hi, lo])))
        return hi, lo

    # -- 读侧（自检与单测用）---------------------------------------------
    def read_holding(self, address: int = 0, count: int = HR_COUNT) -> list[int]:
        with self._lock:
            return list(self._call(self.server.async_getValues(
                self.unit_id, FX_HOLDING, address, count)))

    def read_coils(self, address: int = 0, count: int = 2) -> list[int]:
        with self._lock:
            return [int(bool(v))
                    for v in self._call(self.server.async_getValues(
                        self.unit_id, FX_COILS, address, count))]


class ModbusService:
    """store + 后台 TCP server + 心跳线程。"""

    def __init__(self, config: dict[str, Any]) -> None:
        self.enabled = bool(config.get("enabled", False))
        self.bind = str(config.get("bind", "0.0.0.0"))
        self.port = int(config.get("port", 502))
        self.unit_id = int(config.get("unit_id", 1))
        self.heartbeat_interval_s = float(config.get("heartbeat_interval_s", 1.0))
        self.stale_frame_s = float(config.get("stale_frame_s", 5.0))
        self._guard = WriteGuard()
        self.context = (build_context(self.unit_id, self._guard.action)
                        if self.enabled else None)
        self.store: ModbusStore | None = None
        self._server = None
        self._loop = None
        self._server_thread: threading.Thread | None = None
        self._beat_thread: threading.Thread | None = None
        self._stop = threading.Event()
        self._ready = threading.Event()
        self._verdict_lock = threading.Lock()    # 写判定与清零互斥
        self._accepting = False
        self._verdict_mono: float | None = None  # 线圈上那次判定的画面时刻；清零后 None
        self.error: str | None = None
        # 非空时 PLC 读不到本应用，`IN_USE` 时读到的是别的程序。应用照常运行，能绑上就接上。
        self.problem = ""

    def start(self) -> None:
        if not self.enabled:
            return
        if self._server_thread is not None and self._server_thread.is_alive():
            return
        self._stop.clear()
        self._ready.clear()
        self.error = None
        self.store = None
        self._accepting = True
        self._start_server()
        if not self._ready.wait(timeout=5.0):
            self.stop()
            raise RuntimeError("Modbus server startup timed out")
        if self.error is not None:
            self.stop()
            raise RuntimeError(f"Modbus server failed to start: {self.error}")
        self._beat_thread = threading.Thread(target=self._beat_loop, daemon=True,
                                             name="modbus-heartbeat")
        self._beat_thread.start()

    def _start_server(self) -> None:
        self._server_thread = threading.Thread(target=self._serve, daemon=True,
                                               name="modbus-server")
        self._server_thread.start()

    def _serve(self) -> None:
        """一直提供服务，直到 `stop()`。端口绑不上或服务中断，都隔一会儿再来。"""
        while not self._stop.is_set():
            problem, reason = NOT_AVAILABLE, "the server closed"
            try:
                asyncio.run(self._serve_async())
            except PortError as exc:
                reason = str(exc)
                if exc.errno == errno.EADDRINUSE:
                    problem = IN_USE
            except Exception as exc:  # noqa: BLE001
                if not self._ready.is_set():    # 与端口无关的启动错误，重试没有用
                    self.error = str(exc)
                    LOGGER.error("Modbus server stopped: %s", exc)
                    self._ready.set()
                    return
                reason = str(exc)
            if self._stop.is_set():
                return
            self._down(problem, reason)
            self._ready.set()
            # 间隔不固定：两个应用同时试而都没成功时，下次就错开了。
            self._stop.wait(PORT_RETRY_S * random.uniform(0.75, 1.25))

    def _down(self, problem: str, reason: str) -> None:
        changed = problem != self.problem
        with self._verdict_lock:
            self.problem = problem
            self.store = None
            self._verdict_mono = None
        if changed:
            LOGGER.error("port %s %s: the PLC does not read the results of this app. Trying "
                         "again about every %g s. %s", self.port, problem, PORT_RETRY_S, reason)

    async def _serve_async(self) -> None:
        from pymodbus.server import ModbusTcpServer

        self._loop = asyncio.get_running_loop()
        self._server = ModbusTcpServer(
            context=self.context, address=(self.bind, self.port))
        create = self._server.call_create

        async def bind():
            try:
                return await create()
            except OSError as exc:
                raise PortError(exc) from exc

        self._server.call_create = bind
        try:
            await self._server.serve_forever(background=True)
            self.store = ModbusStore(self._server, self._loop, self._guard,
                                     self.unit_id)
            self.problem = ""
            LOGGER.info("Modbus TCP server on %s:%s unit=%s",
                        self.bind, self.port, self.unit_id)
            self._ready.set()
            if not self._stop.is_set():
                await self._server.serving
        finally:
            await self._server.shutdown()

    def _beat_loop(self) -> None:
        # 过期检查放在这个线程：主循环卡在推理里时它仍然在跑。
        next_beat = time.monotonic() + self.heartbeat_interval_s
        while not self._stop.wait(
                min(max(next_beat - time.monotonic(), 0.0), STALE_CHECK_S)):
            try:
                if not self._server_thread.is_alive():      # 没有它就不会再重试
                    self._down(NOT_AVAILABLE, "the server thread ended")
                    self._start_server()
                if self.store is None:          # 还在等端口
                    next_beat = time.monotonic() + self.heartbeat_interval_s
                    continue
                self.clear_if_stale()
                now = time.monotonic()
                if now >= next_beat:
                    next_beat = max(next_beat + self.heartbeat_interval_s, now)
                    self.store.beat()
            except Exception as exc:  # noqa: BLE001
                LOGGER.warning("heartbeat failed: %s", exc)

    def apply_verdict(self, verdict: Verdict,
                      dimension: DimensionResult | None = None,
                      captured_mono: float | None = None
                      ) -> ModbusFrame | None:
        """有效期从画面采集时刻 `captured_mono`（单调钟）算起，不给时按现在算。"""
        if not self.enabled:
            return None
        if self._server_thread is None:
            raise RuntimeError("Modbus server has not started")
        with self._verdict_lock:
            store = self.store
            if store is None or not self._accepting:
                return None
            try:
                return self._write(store, verdict, dimension, captured_mono)
            except Exception as exc:  # noqa: BLE001
                # 服务刚好中断时不算错误，`_serve` 会重新开始。
                if isinstance(exc, CancelledError) or not store.loop.is_running():
                    return None
                raise

    def _write(self, store: ModbusStore, verdict: Verdict, dimension, captured_mono
               ) -> ModbusFrame | None:
        """调用方持有 `_verdict_lock`。"""
        if verdict.verdict == "PENDING":       # 没有结果：立即清零，不等过期
            self._verdict_mono = None
            store.clear_verdict()
            return None
        # 先记时刻再写：写到一半失败时，过期检查仍会清零。
        self._verdict_mono = (time.monotonic() if captured_mono is None
                              else captured_mono)
        return store.apply_verdict(verdict, dimension=dimension)

    def clear_if_stale(self) -> None:
        """判定所用的画面超过 stale_frame_s 就清零，见 contracts/MODBUS.md。"""
        with self._verdict_lock:
            if self._verdict_mono is None:
                return
            age = time.monotonic() - self._verdict_mono
            if age > self.stale_frame_s:
                self.store.clear_verdict()
                self._verdict_mono = None
                LOGGER.warning("no new verdict for %.1fs: verdict coils cleared", age)

    def invalidate(self) -> None:
        """停止前调用：立即清零，并拒绝之后的判定。"""
        with self._verdict_lock:
            self._accepting = False
            if self._verdict_mono is None:
                return
            try:
                self.store.clear_verdict()
                self._verdict_mono = None
            except Exception as exc:  # noqa: BLE001 - 不能挡住后面的收尾
                LOGGER.warning("could not clear verdict coils: %s", exc)

    def stop(self) -> None:
        if self.enabled:
            self.invalidate()
        self._stop.set()
        if not self.enabled:
            return
        if self._beat_thread is not None:
            self._beat_thread.join(timeout=4.0)
        if self._loop is not None and self._loop.is_running():
            try:
                future = asyncio.run_coroutine_threadsafe(
                    self._server.shutdown(), self._loop)
                future.result(timeout=3.0)
            except Exception as exc:  # noqa: BLE001
                LOGGER.warning("Modbus shutdown failed: %s", exc)
        if self._server_thread is not None:
            self._server_thread.join(timeout=4.0)

    def status(self) -> dict[str, Any]:
        if not self.enabled:
            return {"enabled": False}
        store = self.store
        running = store is not None and store.loop.is_running()
        return {
            "enabled": True,
            "bind": self.bind,
            "port": self.port,
            "unit_id": self.unit_id,
            "running": running,
            "problem": self.problem,
            "writes": store.writes if store is not None else 0,
            "verdict_valid": self._verdict_mono is not None,
            "verdict_cleared": (store.verdict_cleared
                                if store is not None else 0),
            "stale_frame_s": self.stale_frame_s,
            "holding_registers": store.read_holding() if running else [],
            "coils": store.read_coils() if running else [],
            "error": self.error,
        }
