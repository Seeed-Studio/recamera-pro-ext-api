#!/usr/bin/env python3
"""acoustic-camera -- App Center wrapper for the 16 Mic Array Acoustic Camera V0.4.

A thin kit.App that supervises the upstream MIT-licensed aiohttp service
(vendored under service/app/main.py) as a child process and exposes its LAN
web UI on :8093. The wrapper owns NO acoustic code: the vendored service does
the 96 kHz wideband MUSIC imaging, arecord capture and go2rtc/FFmpeg video.

Frameless / model-less (needs_frames=False, needs_model=False): the service
reads ALSA (16 Mic Array) and video (go2rtc :1984 main / FFmpeg RTSP :5554 sub)
directly as root, not through kit frame/audio brokers. kit's primary result
sink is still opened by run_app (GatewayResultSink under appmgr) but stays idle.

Lifecycle: setup -> prepare_runtime (spawn service + wait for HTTP 200) ->
run (supervise/restart child until SIGTERM) -> finish (graceful child stop).

Run on device (via App Center; manual debug):
    python3 -m kit.run /userdata/local/apps/acoustic-camera
"""
from __future__ import annotations

import collections
import os
import subprocess
import threading
import time
import urllib.request
from pathlib import Path

from kit import config as kit_cfg
from kit.app import App, run_app

APP_ID = "acoustic-camera"
# Rockchip INNO USB2 PHY OTG mode (reCamera Pro / RV1126B). Reboots reset it to
# otg/device; the 16 Mic Array only enumerates in host mode.
OTG_MODE_PATH = "/sys/devices/platform/21400000.usb2-phy/otg_mode"
# Literal absolute interpreter (never a computed executable): the service needs
# only system numpy + aiohttp, both present in the firmware site-packages.
SERVICE_PY = "/usr/bin/python3"
STOP_GRACE_S = 6.0
CHILD_HEALTHY_S = 20.0
READY_TIMEOUT_S = 45.0
MAX_LOG_LINES = 400


class AcousticCameraApp(App):
    id = APP_ID
    name = "Acoustic Camera"
    owns_loop = True
    needs_model = False
    needs_frames = False

    ui_port = 8093  # manifest config_schema, apply: restart

    # -- kit lifecycle ----------------------------------------------------- #
    def setup(self, config):
        super().setup(config)
        self._app_dir = Path(kit_cfg.app_dir_of(self)).resolve()
        self._service_main = self._app_dir / "service" / "app" / "main.py"
        self._appdata = Path(kit_cfg.appdata_root()) / APP_ID
        self._appdata.mkdir(parents=True, exist_ok=True)
        self._lock = threading.RLock()
        self._log = collections.deque(maxlen=MAX_LOG_LINES)
        self._child = None
        self._child_started = 0.0
        self._child_failures = 0
        self._next_child_at = 0.0
        self._last_err = ""
        self._port = int(self.ui_port)
        self._t0 = time.time()

    def prepare_runtime(self):
        if not self._service_main.is_file():
            raise RuntimeError(f"service entry missing: {self._service_main}")
        self._ensure_usb_host()
        self._start_child()
        self._wait_ready()

    def _ensure_usb_host(self):
        """Force USB host before spawning the service (array needs ~8-10s to
        enumerate afterwards; the service retries detection). Switching drops
        the usb0 NCM link -- expected, the board uses Ethernet. Never fatal."""
        try:
            phy = Path(OTG_MODE_PATH)
            current = phy.read_text().strip()
            if current == "host":
                self._emit("[acoustic-camera] otg_mode already host")
                return
            phy.write_text("host\n")
            after = phy.read_text().strip()
            self._emit(
                f"[acoustic-camera] otg_mode {current!r} -> {after!r} "
                "(USB host forced; usb0 NCM link drop is expected)")
        except OSError as exc:
            self._emit(f"[acoustic-camera] otg_mode switch skipped: {exc}")

    def run(self):
        while not self._stop_flag:
            self.tick()
            self._reconcile()
            time.sleep(0.5)

    def on_params_changed(self, changed):
        # ui_port is apply:restart (appmgr restarts us). Defensive live rebind.
        if "ui_port" in changed:
            self._port = int(self.ui_port)
            self._stop_child()
            self._next_child_at = 0.0

    def finish(self):
        self._stop_child()
        super().finish()

    # -- child supervision ------------------------------------------------- #
    def _child_env(self):
        env = dict(os.environ)
        env["PYTHONUNBUFFERED"] = "1"
        env["PYTHONDONTWRITEBYTECODE"] = "1"
        return env

    def _start_child(self):
        now = time.monotonic()
        if now < self._next_child_at:
            return
        try:
            proc = subprocess.Popen(
                [SERVICE_PY, "-u", str(self._service_main),
                 "--host", "0.0.0.0", "--port", str(self._port)],
                cwd=str(self._appdata), env=self._child_env(),
                stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                text=True, errors="replace", bufsize=1,
                start_new_session=False, close_fds=True,
            )
        except OSError as exc:
            self._child_failures += 1
            self._next_child_at = now + min(2 ** self._child_failures, 60)
            self._last_err = f"start failed: {exc}"
            self._emit(f"[acoustic-camera] could not start service: {exc}")
            return
        self._child = proc
        self._child_started = now
        threading.Thread(target=self._pump, args=(proc,),
                         name="acoustic-service-log", daemon=True).start()
        self._emit(f"[acoustic-camera] started service pid={proc.pid} port={self._port}")

    def _pump(self, proc):
        try:
            if proc.stdout is None:
                return
            for raw in proc.stdout:
                line = raw.rstrip("\r\n")
                with self._lock:
                    self._log.append(line)
                self._emit("[service] " + line)
        except Exception:
            pass
        finally:
            try:
                if proc.stdout is not None:
                    proc.stdout.close()
            except Exception:
                pass

    def _wait_ready(self):
        deadline = time.monotonic() + READY_TIMEOUT_S
        while time.monotonic() < deadline:
            child = self._child
            if child is None or child.poll() is not None:
                raise RuntimeError(
                    f"service exited during startup (rc={getattr(child,'returncode',None)}): "
                    f"{self._last_err or 'see app.log'}")
            if self._http_ok():
                self._emit(f"[acoustic-camera] web UI ready on http://0.0.0.0:{self._port}/")
                return
            time.sleep(0.3)
        raise RuntimeError(
            f"service not ready on :{self._port} within {READY_TIMEOUT_S}s")

    def _http_ok(self):
        try:
            with urllib.request.urlopen(
                    f"http://127.0.0.1:{self._port}/", timeout=2) as resp:
                return resp.status == 200
        except Exception:
            return False

    def _stop_child(self):
        with self._lock:
            proc, self._child = self._child, None
        if proc is None or proc.poll() is not None:
            return
        try:
            proc.terminate()
            proc.wait(timeout=STOP_GRACE_S)
        except subprocess.TimeoutExpired:
            try:
                proc.kill()
                proc.wait(timeout=2.0)
            except Exception:
                pass
        except Exception:
            pass
        try:
            if proc.stdout is not None:
                proc.stdout.close()
        except Exception:
            pass

    def _reconcile(self):
        with self._lock:
            child = self._child
        if child is not None and child.poll() is None:
            return
        if child is not None:
            lasted = time.monotonic() - self._child_started
            if lasted >= CHILD_HEALTHY_S:
                self._child_failures = 0
            else:
                self._child_failures += 1
            self._last_err = f"service exited rc={child.returncode}"
            self._emit(f"[acoustic-camera] {self._last_err} after {lasted:.1f}s")
            with self._lock:
                self._child = None
            delay = min(2 ** max(self._child_failures, 1), 60)
            self._next_child_at = time.monotonic() + delay
        self._start_child()

    # -- diagnostics ------------------------------------------------------- #
    def _emit(self, message):
        try:
            with (self._appdata / "wrapper.log").open("a", encoding="utf-8") as f:
                f.write(time.strftime("%Y-%m-%d %H:%M:%S ") + message + "\n")
        except OSError:
            pass
        try:
            print(message, flush=True)
        except (BrokenPipeError, OSError, ValueError):
            pass


if __name__ == "__main__":
    run_app(AcousticCameraApp())
