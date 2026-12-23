"""Thread-safe frame store with single-flight cached JPEG, auth cookie, and bounded preview."""
from __future__ import annotations

import hmac
import http.cookies
import io
import json
import socket
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, urlsplit

import numpy as np

SNAPSHOT_MAX_BYTES = 200 * 1024
LIVE_REFRESH_MS = 1000
MAX_CONCURRENT_REQUESTS = 2
REQUEST_TIMEOUT_S = 5.0
AUTH_COOKIE = "vg_preview"

_LIVE_HTML = """<!doctype html>
<html lang="en"><head><meta charset="utf-8"><title>{sid} live</title>
<style>html,body{{margin:0;height:100%;background:#111;color:#ddd;font:14px system-ui}}
#w{{display:flex;align-items:center;justify-content:center;height:100%}}
img{{max-width:100%;max-height:100%;object-fit:contain}}</style></head>
<body><div id="w"><img id="f" alt="live"></div><script>
var img=document.getElementById('f'),b=false;
function t(){{if(b)return;b=true;var n=new Image();
n.onload=function(){{b=false;img.src=n.src}};n.onerror=function(){{b=false}};
n.src='{path}?t='+Date.now()}}t();setInterval(t,{ms});
</script></body></html>"""


def encode_jpeg(rgb: np.ndarray, max_bytes: int = SNAPSHOT_MAX_BYTES) -> bytes | None:
    """Encode RGB array to raw JPEG bytes <= max_bytes via Pillow."""
    from PIL import Image

    base = Image.fromarray(np.ascontiguousarray(rgb), mode="RGB")
    for scale in (1.0, 0.75, 0.5, 0.35, 0.25):
        cur = base if scale == 1.0 else base.resize(
            (max(16, int(base.width * scale)), max(16, int(base.height * scale))), Image.BILINEAR,
        )
        for quality in (85, 70, 55, 40, 25):
            buf = io.BytesIO()
            cur.save(buf, format="JPEG", quality=quality)
            if buf.tell() <= max_bytes:
                return buf.getvalue()
    return None


class FrameStore:
    """Holds latest RGB frame and single-flight caches one JPEG per generation."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._encode_lock = threading.Lock()
        self._rgb: np.ndarray | None = None
        self._gen, self._cached_gen, self._cached_max = 0, -1, -1
        self._cached_jpeg: bytes | None = None

    def put(self, rgb: np.ndarray) -> None:
        with self._lock:
            self._rgb = np.array(rgb, dtype=np.uint8, copy=True)
            self._gen += 1
            self._cached_jpeg = None

    def get(self) -> np.ndarray | None:
        with self._lock:
            return None if self._rgb is None else self._rgb.copy()

    def get_jpeg(self, max_bytes: int = SNAPSHOT_MAX_BYTES) -> bytes | None:
        with self._encode_lock:
            with self._lock:
                if self._rgb is None:
                    return None
                if self._cached_jpeg is not None and self._cached_gen == self._gen and self._cached_max == max_bytes:
                    return self._cached_jpeg
                rgb, gen = self._rgb, self._gen
            jpeg = encode_jpeg(rgb, max_bytes)
            with self._lock:
                if self._gen == gen:
                    self._cached_gen, self._cached_max, self._cached_jpeg = gen, max_bytes, jpeg
            return jpeg


class _PreviewServer(ThreadingHTTPServer):
    request_queue_size = 4
    daemon_threads = True

    def __init__(self, addr, handler, gate: threading.BoundedSemaphore) -> None:
        self._gate = gate
        super().__init__(addr, handler)

    def process_request(self, request, client_address) -> None:
        # Enforce concurrency BEFORE spawning any handler thread.
        if not self._gate.acquire(blocking=False):
            try:
                request.sendall(b"HTTP/1.1 503 Service Unavailable\r\nContent-Length: 16\r\nConnection: close\r\n\r\n{\"error\":\"busy\"}")
            except OSError:
                pass
            self.shutdown_request(request)
            return
        try:
            super().process_request(request, client_address)
        except Exception:
            self._gate.release()
            raise

    def process_request_thread(self, request, client_address) -> None:
        try:
            super().process_request_thread(request, client_address)
        finally:
            self._gate.release()


class _PreviewHandler(BaseHTTPRequestHandler):
    server_version = "vision-generic-preview"
    protocol_version = "HTTP/1.1"
    timeout = REQUEST_TIMEOUT_S
    store: FrameStore
    stream_id: str
    debug_fn: object
    auth_token: str

    def _send_bytes(self, code: int, ctype: str, body: bytes, *, extra_headers: list[tuple[str, str]] = ()) -> None:
        self.send_response(code)
        self.send_header("Cache-Control", "no-store")
        for k, v in extra_headers:
            self.send_header(k, v)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def _token_from_request(self, query: str) -> str:
        auth = self.headers.get("Authorization", "")
        if auth.startswith("Bearer "):
            return auth[7:]
        if vals := parse_qs(query).get("token"):
            return vals[0]
        raw_cookie = self.headers.get("Cookie", "")
        if raw_cookie:
            jar = http.cookies.SimpleCookie()
            try:
                jar.load(raw_cookie)
                if AUTH_COOKIE in jar:
                    return jar[AUTH_COOKIE].value
            except http.cookies.CookieError:
                return ""
        return ""

    def _authorized(self, query: str) -> bool:
        if not self.auth_token:
            return True
        candidate = self._token_from_request(query)
        return bool(candidate) and hmac.compare_digest(candidate.encode("utf-8"), self.auth_token.encode("utf-8"))

    def do_GET(self) -> None:  # noqa: N802
        parts = urlsplit(self.path)
        path = parts.path
        if path == "/healthz":
            self._send_bytes(200, "application/json", b'{"ok":true}')
            return
        if not self._authorized(parts.query):
            self._send_bytes(401, "application/json", b'{"error":"unauthorized"}')
            return
        if path in ("/", "/live", f"/live/{self.stream_id}"):
            html = _LIVE_HTML.format(sid=self.stream_id, path=f"/preview/{self.stream_id}.jpg", ms=LIVE_REFRESH_MS).encode("utf-8")
            hdrs = []
            if self.auth_token and (parse_qs(parts.query).get("token") or self.headers.get("Authorization", "").startswith("Bearer ")):
                hdrs.append(("Set-Cookie", f"{AUTH_COOKIE}={self.auth_token}; Path=/; HttpOnly; SameSite=Strict"))
            self._send_bytes(200, "text/html; charset=utf-8", html, extra_headers=hdrs)
            return
        if path == "/debug/decode":
            info = self.debug_fn() if callable(self.debug_fn) else {}
            self._send_bytes(200, "application/json", json.dumps(info).encode("utf-8"))
            return
        if path not in ("/preview.jpg", f"/preview/{self.stream_id}.jpg"):
            self.send_error(404, "not found")
            return
        jpeg = self.store.get_jpeg(SNAPSHOT_MAX_BYTES)
        if jpeg is None:
            self._send_bytes(503, "application/json", b'{"error":"no frame yet"}')
            return
        self._send_bytes(200, "image/jpeg", jpeg)

    def log_message(self, fmt: str, *args) -> None:
        return


def cap_osd_payload(osd: list[dict], max_bytes: int = 64 * 1024, *, envelope_extra: dict | None = None) -> list[dict]:
    """Trim OSD result items so the compact JSON envelope matching kit/app.py stays <= max_bytes."""
    # Reserve 24 bytes per timing field (exceeds any decimal or scientific float repr of round(x, 3)).
    pad = "9" * 24
    env = {"events": [], "inference_time_ms": pad, "pipeline_ms": pad, "stream_id": "camera-0"}
    if envelope_extra:
        env.update(envelope_extra)

    def _size(n: int) -> int:
        env["results"] = osd[:n]
        return len(json.dumps(env, separators=(",", ":")).encode("utf-8"))

    if _size(len(osd)) <= max_bytes:
        return osd
    lo, hi = 0, len(osd)
    while lo < hi:
        mid = (lo + hi + 1) // 2
        lo, hi = (mid, hi) if _size(mid) <= max_bytes else (lo, mid - 1)
    return osd[:lo]


def start_preview_server(
    store: FrameStore, stream_id: str, bind: str = "127.0.0.1", port: int = 8099,
    debug_fn=None, auth_token: str = "",
) -> ThreadingHTTPServer:
    if bind not in ("127.0.0.1", "::1", "localhost") and not auth_token:
        raise ValueError("non-loopback preview bind requires auth_token")
    if any(ord(ch) < 0x21 or ord(ch) > 0x7E or ch in ';",\\' for ch in auth_token):
        raise ValueError("auth_token must contain printable non-delimiter ASCII characters")
    handler = type(
        "VisionGenericPreviewHandler", (_PreviewHandler,),
        {
            "store": store, "stream_id": stream_id,
            "debug_fn": staticmethod(debug_fn) if callable(debug_fn) else debug_fn,
            "auth_token": auth_token,
        },
    )
    server_cls = type("BoundPreviewServer", (_PreviewServer,), {"address_family": socket.AF_INET6 if ":" in bind else socket.AF_INET})
    server = server_cls((bind, port), handler, threading.BoundedSemaphore(MAX_CONCURRENT_REQUESTS))
    threading.Thread(target=server.serve_forever, daemon=True, name="vg-preview").start()
    return server
