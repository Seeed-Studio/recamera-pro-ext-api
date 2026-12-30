"""Two fixed, video-only reCamera sources. Never accept URLs from clients."""

import asyncio
import logging
import struct
import time
from contextlib import suppress

from aiohttp import ClientSession, ClientTimeout, WSMsgType, web

CODEC = "hvc1.1.6.L153.B0"
MAIN = "http://127.0.0.1:1984/api/ws?src=main"
SUB = "rtsp://127.0.0.1:5554/live/1"


def stamp(frame):
    return struct.pack(">d", time.monotonic() * 1000) + frame


async def main_stream(ws):
    timeout = ClientTimeout(total=None, sock_connect=3)
    async with ClientSession(timeout=timeout) as session:
        async with session.ws_connect(MAIN, compress=0, receive_timeout=5) as upstream:
            await upstream.send_json({"type": "mse", "value": CODEC})
            hello = await upstream.receive_json()
            if hello.get("type") != "mse" or "hvc1." not in hello.get("value", ""):
                raise RuntimeError("No H.265 stream")
            await ws.send_json({"type": "mse", "value": hello["value"]})
            # The MP4 init segment can precede the first HEVC keyframe by ~10 s.
            # Restore the normal read timeout once media fragments start.
            waiting_for_media = True
            while True:
                part = await upstream.receive(timeout=12 if waiting_for_media else 5)
                if part.type != WSMsgType.BINARY:
                    break
                if part.data[4:8] not in (b"ftyp", b"moov"):
                    waiting_for_media = False
                await asyncio.wait_for(ws.send_bytes(stamp(part.data)), 2)


class Preview:
    """A single fallback decoder shared across clients. Only keep the newest frame."""

    def __init__(self):
        self.events = set()
        self.task = None
        self.last = None

    async def decode(self):
        proc = await asyncio.create_subprocess_exec(
            "ffmpeg",
            "-nostdin",
            "-loglevel",
            "error",
            "-rtsp_transport",
            "tcp",
            "-analyzeduration",
            "150000",
            "-probesize",
            "100000",
            "-threads",
            "2",
            "-i",
            SUB,
            "-map",
            "0:v:0",
            "-an",
            "-vf",
            "fps=10",
            "-threads",
            "1",
            "-pix_fmt",
            "yuvj420p",
            "-vcodec",
            "mjpeg",
            "-q:v",
            "5",
            "-f",
            "mjpeg",
            "pipe:1",
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.DEVNULL,
            limit=1024 * 1024,
        )
        try:
            while True:
                jpeg = await asyncio.wait_for(proc.stdout.readuntil(b"\xff\xd9"), 6)
                if not jpeg.startswith(b"\xff\xd8"):
                    raise ValueError("Invalid JPEG")
                self.last = stamp(jpeg)
                for e in self.events:
                    e.set()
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

    async def stream(self, ws):
        ready = asyncio.Event()
        self.events.add(ready)
        if self.task is None:
            self.task = asyncio.create_task(self.decode())
        try:
            await ws.send_json({"type": "jpeg"})
            while True:
                await asyncio.wait_for(ready.wait(), 7)
                ready.clear()
                await asyncio.wait_for(ws.send_bytes(self.last), 2)
        finally:
            self.events.discard(ready)
            if not self.events:
                task, self.task = self.task, None
                task.cancel()
                await asyncio.gather(task, return_exceptions=True)
                self.last = None


class Video:
    def __init__(self):
        self.preview = Preview()

    async def socket(self, req):
        if req.headers.get("Origin") != "http://" + req.headers["Host"]:
            raise web.HTTPForbidden()
        ws = web.WebSocketResponse(heartbeat=10, compress=False, max_msg_size=512)
        await ws.prepare(req)
        try:
            mode = await ws.receive_str(timeout=5)
            if mode not in ("main", "sub"):
                await ws.close(code=4002)
                return ws
            send = asyncio.create_task(
                main_stream(ws) if mode == "main" else self.preview.stream(ws)
            )
            closed = asyncio.create_task(ws.receive())
            try:
                done, _ = await asyncio.wait(
                    [send, closed], return_when=asyncio.FIRST_COMPLETED
                )
                for f in done:
                    f.result()
            finally:
                send.cancel()
                closed.cancel()
                await asyncio.gather(send, closed, return_exceptions=True)
        except (TimeoutError, TypeError, ConnectionError, asyncio.IncompleteReadError):
            pass
        except Exception as exc:
            logging.getLogger(__name__).warning("Video stopped: %s", type(exc).__name__)
        await ws.close()
        return ws
