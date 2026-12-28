"""LAN search UI + JSON API for clip-search (stdlib http.server only).

Read-only demo surface: search, stats, thumbnails, latest preview frame.
The NPU is owned by the app's frame loop, so /api/search posts a request to
the loop and blocks on a Future (same pattern as face-recognition cmd_server).
"""
import json
import os
import threading
import time
from concurrent.futures import Future, TimeoutError as FutureTimeout
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import urlparse, parse_qs

import cv2
import numpy as np

MAX_K = 20
SEARCH_TIMEOUT = 20.0
MAX_IMAGE_BYTES = 8 * 1024 * 1024      # uploaded query image cap (413 above)
MAX_IMAGE_PIXELS = 40_000_000          # decode-bomb guard (~40 MP)


class SearchServer:
    def __init__(self, ops, port=8230, host="0.0.0.0", ui_path=None):
        self.ops = ops
        self.port = int(port)
        self.host = host
        self.ui_path = ui_path
        self.httpd = None
        self.thread = None

    def start(self):
        ops = self.ops
        ui_path = self.ui_path

        class Handler(BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def log_message(self, fmt, *args):
                pass  # keep app.log clean; errors go to stderr via exceptions

            def _send(self, code, body, ctype="application/json; charset=utf-8",
                      extra=None):
                if isinstance(body, str):
                    body = body.encode("utf-8")
                self.send_response(code)
                self.send_header("Content-Type", ctype)
                self.send_header("Content-Length", str(len(body)))
                self.send_header("Cache-Control", "no-store")
                for k, v in (extra or {}).items():
                    self.send_header(k, v)
                self.end_headers()
                try:
                    self.wfile.write(body)
                except (BrokenPipeError, ConnectionResetError):
                    pass

            def _json(self, code, obj):
                self._send(code, json.dumps(obj, ensure_ascii=False))

            def do_GET(self):
                u = urlparse(self.path)
                q = parse_qs(u.query)
                try:
                    if u.path in ("/", "/index.html"):
                        with open(ui_path, "rb") as f:
                            self._send(200, f.read(), "text/html; charset=utf-8")
                    elif u.path == "/api/search":
                        text = (q.get("q", [""])[0]).strip()
                        k = min(MAX_K, max(1, int(q.get("k", ["5"])[0])))
                        if not text:
                            return self._json(400, {"ok": False, "err": "empty query"})
                        fut = Future()
                        ops.submit_search(text, k, fut)
                        try:
                            res = fut.result(timeout=SEARCH_TIMEOUT)
                        except FutureTimeout:
                            return self._json(504, {"ok": False, "err": "search timeout (frame loop busy?)"})
                        except Exception as e:
                            return self._json(500, {"ok": False, "err": str(e)[:200]})
                        self._json(200, res)
                    elif u.path == "/api/similar":
                        vid = q.get("id", [None])[0]
                        thumb = q.get("thumb", [None])[0]
                        default_k = str(getattr(ops, "top_k", 5))
                        k = min(MAX_K, max(1, int(q.get("k", [default_k])[0])))
                        if vid is not None:
                            try:
                                vid = int(vid)
                            except ValueError:
                                return self._json(400, {"ok": False, "err": "id must be an integer"})
                        if vid is None and not thumb:
                            return self._json(400, {"ok": False, "err": "id or thumb required"})
                        res = ops.find_similar(vid=vid, thumb=thumb, k=k)
                        if res is None:
                            return self._json(404, {"ok": False, "err": "record not found"})
                        self._json(200, res)
                    elif u.path == "/api/stats":
                        self._json(200, ops.stats())
                    elif u.path == "/api/latest.jpg":
                        data = ops.latest_jpeg()
                        if data is None:
                            return self._json(404, {"ok": False, "err": "no frame yet"})
                        self._send(200, data, "image/jpeg")
                    elif u.path.startswith("/thumbs/"):
                        p = ops.thumb_path(u.path[len("/thumbs/"):])
                        if p is None:
                            return self._json(404, {"ok": False, "err": "not found"})
                        with open(p, "rb") as f:
                            self._send(200, f.read(), "image/jpeg",
                                       {"Cache-Control": "public, max-age=86400"})
                    else:
                        self._json(404, {"ok": False, "err": "not found"})
                except Exception as e:
                    try:
                        self._json(500, {"ok": False, "err": str(e)[:200]})
                    except Exception:
                        pass

            def _search_image(self, u, q, n):
                """POST /api/search_image -- body = raw JPEG/PNG bytes."""
                if n <= 0:
                    return self._json(400, {"ok": False, "err": "empty body; upload raw JPEG/PNG bytes"})
                if n > MAX_IMAGE_BYTES:
                    # do not drain an oversized body; close the connection
                    self.close_connection = True
                    return self._send(413, json.dumps(
                        {"ok": False, "err": "image too large (max 8MB)"}),
                        extra={"Connection": "close"})
                body = self.rfile.read(n)
                default_k = str(getattr(ops, "top_k", 5))
                try:
                    k = min(MAX_K, max(1, int(q.get("k", [default_k])[0])))
                except ValueError:
                    k = int(default_k)
                bgr = cv2.imdecode(np.frombuffer(body, np.uint8), cv2.IMREAD_COLOR)
                if bgr is None:
                    return self._json(400, {"ok": False, "err": "cannot decode image; upload raw JPEG/PNG bytes"})
                if bgr.shape[0] * bgr.shape[1] > MAX_IMAGE_PIXELS:
                    return self._json(400, {"ok": False, "err": "image resolution too large (max 40MP)"})
                # imdecode yields BGR; CLIP preprocess expects RGB
                rgb = cv2.cvtColor(bgr, cv2.COLOR_BGR2RGB)
                fut = Future()
                ops.submit_search_image(rgb, k, fut)
                try:
                    res = fut.result(timeout=SEARCH_TIMEOUT)
                except FutureTimeout:
                    return self._json(504, {"ok": False, "err": "image search timeout (frame loop busy?)"})
                except Exception as e:
                    return self._json(500, {"ok": False, "err": str(e)[:200]})
                self._json(200, res)

            def do_POST(self):
                u = urlparse(self.path)
                q = parse_qs(u.query)
                try:
                    n = int(self.headers.get("Content-Length", 0))
                    if u.path == "/api/search_image":
                        return self._search_image(u, q, n)
                    if n > 65536:
                        return self._json(413, {"ok": False, "err": "body too large"})
                    if n:
                        self.rfile.read(n)
                    if u.path == "/api/capture":
                        ops.request_capture()
                        self._json(200, {"ok": True})
                    elif u.path == "/api/clear":
                        ops.clear_db()
                        self._json(200, {"ok": True})
                    else:
                        self._json(404, {"ok": False, "err": "not found"})
                except Exception as e:
                    self._json(500, {"ok": False, "err": str(e)[:200]})

        self.httpd = ThreadingHTTPServer((self.host, self.port), Handler)
        self.httpd.daemon_threads = True
        self.thread = threading.Thread(target=self.httpd.serve_forever,
                                       name="clip-search-http", daemon=True)
        self.thread.start()
        print(f"[clip-search] UI http://{self.host}:{self.port}/", flush=True)

    def stop(self):
        if self.httpd:
            try:
                self.httpd.shutdown()
                self.httpd.server_close()
            except Exception:
                pass
