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

MAX_K = 20
SEARCH_TIMEOUT = 20.0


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

            def do_POST(self):
                u = urlparse(self.path)
                try:
                    n = int(self.headers.get("Content-Length", 0))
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
