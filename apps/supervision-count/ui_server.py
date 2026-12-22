"""supervision-count LAN console (stdlib http.server, no extra deps).

Fixes the two demo complaints:
  * blur  -> the app now runs on the 720p sub-stream and encodes JPEG q82;
  * stale -> MJPEG is condition-driven: every client is woken on each NEW
    frame and always receives the latest one (no fixed-sleep resend of a
    stale buffer, no per-client backlog). A JS onerror fallback switches to
    /snapshot.jpg polling if multipart streaming is unavailable.

Endpoints: /  /stream.mjpg  /snapshot.jpg  /api/stats  /api/health
"""
from __future__ import annotations

import json
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

PAGE = """<!doctype html><html><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>reCamera Pro - Supervision Count</title>
<style>body{font-family:sans-serif;background:#111;color:#eee;margin:0;padding:16px}
img{max-width:100%;border:1px solid #333}#stats{display:flex;gap:16px;margin:12px 0;flex-wrap:wrap}
.card{background:#1c1c1c;padding:10px 18px;border-radius:8px;min-width:96px}
.card b{display:block;font-size:26px;color:#4fc3f7}small{color:#999}</style></head><body>
<h2>Supervision Count &mdash; Line Crossing + Dwell Heatmap</h2>
<div id="stats"></div><img id="view" src="/stream.mjpg" alt="live stream">
<p><small>IN/OUT: directed line crossing &middot; orange boxes: inside dwell zone
&middot; heatmap: accumulated dwell time (log scale) &middot; red OSD text is
burned in by the camera firmware, not by this app.</small></p>
<script>
async function tick(){try{const r=await fetch('/api/stats',{cache:'no-store'});const s=await r.json();
document.getElementById('stats').innerHTML=
[['IN',s.in_count],['OUT',s.out_count],['People now',s.people_now],['In zone',s.zone_now],
['FPS',s.fps],['Stream',s.stream_w+'x'+s.stream_h],['Uptime',Math.floor(s.uptime_s/60)+'m'],
['RSS MB',s.rss_mb]]
.map(x=>`<div class="card"><b>${x[1]}</b><small>${x[0]}</small></div>`).join('');}catch(e){}}
tick();setInterval(tick,1000);
// fallback: if multipart streaming fails, poll snapshots instead
const v=document.getElementById('view');let fb=false;
v.onerror=()=>{if(fb)return;fb=true;setInterval(()=>{v.src='/snapshot.jpg?t='+Date.now();},500);};
</script></body></html>"""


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
    def __init__(self, core, port: int):
        self.core = core
        self.port = int(port)
        self.hub = _Hub()
        hub = self.hub
        core_ref = core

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

            def do_GET(self):
                try:
                    path = self.path.split("?")[0]
                    if path == "/":
                        self._send(200, "text/html; charset=utf-8", PAGE.encode())
                    elif path == "/snapshot.jpg":
                        with hub.cond:
                            j = hub.jpeg
                        if j:
                            self._send(200, "image/jpeg", j)
                        else:
                            self._send(503, "text/plain", b"no frame yet")
                    elif path == "/api/stats":
                        self._send(200, "application/json",
                                   json.dumps(core_ref.stats()).encode())
                    elif path == "/api/health":
                        st = core_ref.stats()
                        self._send(200, "application/json", json.dumps(
                            {"ok": not st["last_err"], "err": st["last_err"],
                             "frames": st["frames"]}).encode())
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
