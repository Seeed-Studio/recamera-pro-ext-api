"""Shared ALSA capture, acoustic processing and same-origin WebSocket clients."""

import asyncio
import json
import logging
import time
from collections import deque
from contextlib import suppress
from pathlib import Path

from aiohttp import WSMsgType, web

from engine import FS, SAMPLES, Engine, Settings
from mic16.usb_identity import ArrayError, alsa_device

BLOCK = SAMPLES * 16 * 4

# After the wrapper forces USB host, the array needs ~8-10s to enumerate and
# create its ALSA card. Retry detection with a bounded window before reporting
# a real error; the UI shows a "detecting" notice meanwhile.
DETECT_TOTAL_S = 30.0
DETECT_INTERVAL_S = 2.0
ARRAY_USB_IDS = {("2886", "0201"), ("2886", "0202")}


def device():
    return alsa_device(fs=FS)


def usb_array_present():
    """lsusb-equivalent sysfs check: is the array visible on the USB bus?"""
    try:
        entries = list(Path("/sys/bus/usb/devices").iterdir())
    except OSError:
        return False
    for dev in entries:
        try:
            vid = (dev / "idVendor").read_text().strip().lower()
            pid = (dev / "idProduct").read_text().strip().lower()
        except OSError:
            continue
        if (vid, pid) in ARRAY_USB_IDS:
            return True
    return False


def classify(exc):
    """arrayMissing + array visible on USB but no ALSA card => the kernel has
    no USB audio support (factory boot.img). Identification logic itself stays
    in mic16/usb_identity.py, untouched."""
    if (
        isinstance(exc, ArrayError)
        and exc.code == "arrayMissing"
        and usb_array_present()
    ):
        return ArrayError(
            "kernelNoUsbAudio",
            "当前内核缺少 USB audio 支持，请刷入研发 boot.img 后重试",
        )
    return exc


def counters():
    values = list(map(int, Path("/proc/stat").read_text().splitlines()[0].split()[1:9]))
    return sum(values), sum(values[3:5])


class Service:
    def __init__(self):
        self.settings = Settings()
        self.watchers = set()
        self.task = None
        self.last = None
        self.errors = 0
        self.drops = 0
        self.serial = 0
        self.cpu = counters()
        self.stats = {}
        self.laststats = 0

    def publish(self, data, pixels=b""):
        self.last = (
            json.dumps(
                data, ensure_ascii=False, allow_nan=False, separators=(",", ":")
            ).encode()
            + b"\n"
            + pixels
        )
        for ready in self.watchers:
            ready.set()

    def monitor(self, now):
        if now - self.laststats < 1:
            return
        t, i = counters()
        cpu = 100 * (1 - (i - self.cpu[1]) / max(t - self.cpu[0], 1))
        self.cpu = (t, i)
        mem = {
            a.split(":")[0]: int(a.split()[1])
            for a in Path("/proc/meminfo").read_text().splitlines()
            if a.startswith(("MemTotal:", "MemAvailable:"))
        }
        self.stats = {
            "cpu": round(cpu),
            "ram": round((mem["MemTotal"] - mem["MemAvailable"]) / 1024),
        }
        self.laststats = now

    async def capture(self, q, dev):
        proc = await asyncio.create_subprocess_exec(
            "arecord",
            "-q",
            "--fatal-errors",
            "-D",
            dev,
            "-c",
            "16",
            "-r",
            "96000",
            "-f",
            "S32_LE",
            "-t",
            "raw",
            "--period-size=960",
            "--buffer-size=19200",
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
            limit=BLOCK * 2,
        )
        try:
            while True:
                try:
                    async with asyncio.timeout(2):
                        raw = await proc.stdout.readexactly(BLOCK)
                except asyncio.IncompleteReadError:
                    err = (await proc.stderr.read(512)).decode(errors="replace")
                    if "busy" in err.lower():
                        raise ArrayError(
                            "arrayBusy",
                            "阵列正被其他程序占用（如系统声学服务），请停止占用后重试",
                        ) from None
                    raise ArrayError(
                        "inputInterrupted",
                        err or "16 Mic Array 输入中断",
                    ) from None
                if q.full():
                    q.get_nowait()
                    self.drops += 1
                q.put_nowait((time.monotonic() - SAMPLES / (2 * FS), raw))
        finally:
            if proc.returncode is None:
                with suppress(ProcessLookupError):
                    proc.terminate()
                try:
                    await asyncio.wait_for(proc.communicate(), 1)
                except TimeoutError:
                    with suppress(ProcessLookupError):
                        proc.kill()
                    await proc.communicate()

    async def process(self, q, engine):
        times = deque(maxlen=51)
        while True:
            center, block = await q.get()
            start = time.monotonic()
            s = self.settings
            data, pixels = await asyncio.to_thread(engine.process, block, s)
            if s != self.settings:
                continue
            now = time.monotonic()
            times.append(now)
            self.monitor(now)
            self.serial += 1
            data.update(
                self.stats,
                frame=self.serial,
                center_ms=round(center * 1000),
                errors=self.errors,
                drops=self.drops,
                fps=round((len(times) - 1) / (now - times[0]), 1)
                if len(times) > 1
                else 0,
                ms=round((now - start) * 1000, 1),
            )
            self.publish(data, pixels)

    async def detect_device(self):
        """Bounded retry (<=30s, every 2s) while the array enumerates."""
        deadline = time.monotonic() + DETECT_TOTAL_S
        while True:
            try:
                return await asyncio.to_thread(device)
            except ArrayError as exc:
                exc = classify(exc)
                remaining = deadline - time.monotonic()
                if remaining <= 0 or exc.code == "arrayMultiple":
                    raise exc
                self.publish(
                    {
                        "state": "detecting",
                        "code": "arrayDetecting",
                        "message": str(exc)[:180],
                        "errors": self.errors,
                    }
                )
                await asyncio.sleep(min(DETECT_INTERVAL_S, remaining))

    async def run(self):
        while True:
            tasks = []
            try:
                dev = await self.detect_device()
                q = asyncio.Queue(maxsize=1)
                engine = await asyncio.to_thread(Engine)
                await asyncio.to_thread(engine.warm, self.settings)
                tasks = [
                    asyncio.create_task(self.capture(q, dev)),
                    asyncio.create_task(self.process(q, engine)),
                ]
                done, _ = await asyncio.wait(tasks, return_when=asyncio.FIRST_COMPLETED)
                for t in done:
                    t.result()
            except Exception as exc:
                self.errors += 1
                if self.errors <= 3:
                    logging.getLogger(__name__).exception("capture / engine error")
                code = "captureRetry"
                if isinstance(exc, ArrayError):
                    code = exc.code
                elif isinstance(exc, TimeoutError):
                    code = "captureTimeout"
                self.publish(
                    {
                        "state": "error",
                        "code": code,
                        "message": str(exc)[:180] or "采集超时",
                        "errors": self.errors,
                    }
                )
            finally:
                for t in tasks:
                    t.cancel()
                await asyncio.gather(*tasks, return_exceptions=True)
            await asyncio.sleep(2)

    async def send(self, ws, ready):
        while True:
            await ready.wait()
            ready.clear()
            async with asyncio.timeout(3):
                await ws.send_bytes(self.last)

    async def socket(self, req):
        if req.headers.get("Origin") != "http://" + req.headers["Host"]:
            raise web.HTTPForbidden()
        ws = web.WebSocketResponse(heartbeat=12, max_msg_size=1024, compress=False)
        await ws.prepare(req)
        ready = asyncio.Event()
        self.watchers.add(ready)
        if self.task is None:
            self.task = asyncio.create_task(self.run())
        sender = asyncio.create_task(self.send(ws, ready))
        sender.add_done_callback(
            lambda t: asyncio.create_task(ws.close()) if not t.cancelled() else None
        )
        try:
            async for message in ws:
                if message.type != WSMsgType.TEXT:
                    break
                try:
                    self.settings = self.settings.changed(json.loads(message.data))
                except (ValueError, TypeError):
                    await ws.close(code=4002)
                    break
        finally:
            # A lost transport can cancel this handler during any await.
            # Release the subscription and signal capture before waiting on I/O.
            self.watchers.discard(ready)
            closing = [sender]
            if not self.watchers and self.task:
                closing.append(self.task)
                self.task = None
                self.last = None
            for task in closing:
                task.cancel()
            await asyncio.shield(asyncio.gather(*closing, return_exceptions=True))
        return ws


async def favicon(req):
    return web.Response(status=204)
