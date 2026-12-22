"""supervision-count v0.2 LAN console (stdlib http.server, no extra deps).

Block-orchestration UI: live MJPEG + top-level stat cards + per-component
stat cards + preset templates + a full pipeline editor (enable switches,
per-component JSON params, add/remove, detector/tracker settings).

Endpoints:
  /                console page
  /stream.mjpg     condition-driven MJPEG (latest frame, no stale resend)
  /snapshot.jpg    single latest frame (JS polling fallback)
  /api/stats       engine stats snapshot (1s UI tick)
  /api/health      liveness
  /api/pipeline    GET current config + palette | POST apply (400 on error)
  /api/presets     GET preset list + full configs
  /api/preset      POST {"name": ...} apply a preset
"""
from __future__ import annotations

import json
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pipeline as pl

# JSON param templates offered by the UI when adding a new component.
TEMPLATES = {
    "line_counter": {"a": [0.88, 0.6], "b": [0.12, 0.6], "in": "right"},
    "zone_dwell": {"polygon": [[0.1, 0.62], [0.9, 0.62], [0.9, 0.98], [0.1, 0.98]]},
    "heatmap": {"cell": 32, "polygon": []},
    "speed": {"points": [[0.25, 0.7], [0.75, 0.7], [0.9, 0.95], [0.1, 0.95]],
              "width_m": 25.0, "height_m": 250.0, "history_s": 2.0},
    "geometry": {"lines": [], "polygons": []},
    "boxes": {"color": [0, 220, 0], "thickness": 2},
    "labels": {"color": [255, 255, 255], "include_dwell": True},
    "traces": {"length": 30, "color": [0, 220, 255]},
    "heat_overlay": {"opacity": 0.55},
    "hud": {"prefix": ""},
    "console": {},
    "stats": {"interval": 1.0},
    "csv": {"filename": "events.csv", "max_bytes": 1000000},
    "alert": {"metric": "people_now", "op": ">=", "threshold": 5,
              "url": "http://127.0.0.1:9/hook", "cooldown_s": 60},
}

import os

_PAGE_PATH = os.path.join(os.path.dirname(os.path.abspath(__file__)),
                          "ui_page.html")
with open(_PAGE_PATH, encoding="utf-8") as _f:
    PAGE = _f.read()



class _Hub:
    """Latest-frame hub: one producer (frame loop), N MJPEG consumers."""

    def __init__(self):
        self.cond = threading.Condition()
        self.jpeg = None
        self.seq = 0
        self.running = True

    def push(self, jpeg: bytes):
        with self.cond:
            self.jpeg = jpeg
            self.seq += 1
            self.cond.notify_all()

    def stop(self):
        with self.cond:
            self.running = False
            self.cond.notify_all()


class UiServer:
    def __init__(self, engine, port: int):
        self.engine = engine
        self.port = int(port)
        self.hub = _Hub()
        hub = self.hub
        eng = engine

        class Handler(BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def log_message(self, *a):
                pass

            def _send(self, code, ctype, body):
                self.send_response(code)
                self.send_header("Content-Type", ctype)
                self.send_header("Content-Length", str(len(body)))
                self.send_header("Cache-Control", "no-store")
                self.end_headers()
                self.wfile.write(body)

            def _json(self, code, obj):
                self._send(code, "application/json",
                           json.dumps(obj, ensure_ascii=False).encode())

            def _body(self):
                n = int(self.headers.get("Content-Length") or 0)
                if n <= 0 or n > 262144:
                    raise ValueError("body missing or too large")
                return json.loads(self.rfile.read(n))

            def do_GET(self):
                try:
                    path = self.path.split("?")[0]
                    if path == "/":
                        self._send(200, "text/html; charset=utf-8",
                                   PAGE.encode())
                    elif path == "/snapshot.jpg":
                        with hub.cond:
                            j = hub.jpeg
                        if j:
                            self._send(200, "image/jpeg", j)
                        else:
                            self._send(503, "text/plain", b"no frame yet")
                    elif path == "/api/stats":
                        self._json(200, eng.stats())
                    elif path == "/api/health":
                        st = eng.stats()
                        self._json(200, {"ok": not st["last_err"],
                                         "err": st["last_err"],
                                         "frames": st["frames"]})
                    elif path == "/api/pipeline":
                        pl._ensure_loaded()
                        self._json(200, {
                            "config": eng.config,
                            "palette": {t: c.kind
                                        for t, c in pl.REGISTRY.items()},
                            "presets": _preset_names(),
                            "templates": TEMPLATES})
                    elif path == "/api/presets":
                        self._json(200, _all_presets())
                    elif path == "/stream.mjpg":
                        self.send_response(200)
                        self.send_header("Content-Type",
                                         "multipart/x-mixed-replace; boundary=frame")
                        self.send_header("Cache-Control",
                                         "no-store, no-cache, must-revalidate")
                        self.send_header("Pragma", "no-cache")
                        self.send_header("Expires", "0")
                        self.send_header("Connection", "close")
                        self.end_headers()
                        my_seq = -1
                        while True:
                            with hub.cond:
                                if my_seq == hub.seq:
                                    hub.cond.wait(timeout=5.0)
                                if not hub.running:
                                    break
                                j = hub.jpeg
                                my_seq = hub.seq
                            if j is None:
                                continue
                            self.wfile.write(
                                b"\r\n--frame\r\nContent-Type: image/jpeg\r\n"
                                b"Content-Length: " + str(len(j)).encode()
                                + b"\r\n\r\n" + j + b"\r\n")
                            self.wfile.flush()
                    else:
                        self._send(404, "text/plain", b"not found")
                except (BrokenPipeError, ConnectionResetError, TimeoutError):
                    pass
                except Exception:
                    pass

            def do_POST(self):
                try:
                    path = self.path.split("?")[0]
                    if path == "/api/pipeline":
                        cfg = self._body()
                        norm = eng.apply_config(cfg)
                        self._json(200, norm)
                    elif path == "/api/preset":
                        name = (self._body() or {}).get("name", "")
                        norm = eng.apply_preset(name)
                        self._json(200, norm)
                    else:
                        self._send(404, "text/plain", b"not found")
                except pl.ConfigError as e:
                    self._json(400, {"error": str(e)})
                except KeyError:
                    self._json(400, {"error": "unknown preset"})
                except (ValueError, TypeError) as e:
                    self._json(400, {"error": f"bad request: {e}"})
                except (BrokenPipeError, ConnectionResetError, TimeoutError):
                    pass
                except Exception as e:
                    self._json(500, {"error": str(e)})

        self._srv = ThreadingHTTPServer(("0.0.0.0", self.port), Handler)
        self._srv.daemon_threads = True
        self._thread = threading.Thread(target=self._srv.serve_forever,
                                        daemon=True)

    def start(self):
        self._thread.start()

    def push(self, jpeg: bytes):
        self.hub.push(jpeg)

    def stop(self):
        self.hub.stop()
        try:
            self._srv.shutdown()
            self._srv.server_close()
        except Exception:
            pass


def _preset_names():
    from presets import _PRESETS
    return list(_PRESETS)


def _all_presets():
    from presets import _PRESETS, get_preset_config
    return {n: get_preset_config(n) for n in _PRESETS}
