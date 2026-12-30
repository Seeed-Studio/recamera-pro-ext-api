#!/usr/bin/env python3
"""App Center managed wrapper for the static ARM64 webrtc-intercom binary.

Demonstrates how a vendor App Center package supervises a compiled Go binary
without using camera.frames or NPU resources:
  - stages the Go executable as package-root ``run`` (which
    ``market/appmgr/installer.py:_set_extracted_modes`` preserves as ``0755``);
  - starts the child and completes a child-specific ``--ready-fd`` readiness
    handshake inside ``prepare_runtime()`` so kit only signals READY after the
    signaling socket is bound and verified;
  - reads effective parameters from manifest ``config_schema`` plus optional
    overrides in ``<appdata_root()>/<id>/webrtc.json`` (distinguishing missing
    keys from explicit empty values such as ``{"ai_ws_url": ""}``);
  - passes secrets (Bearer token, TURN credential) via environment variables
    rather than argv, and always executes ``super().finish()`` during teardown.
"""
from __future__ import annotations

import json
import os
import select
import signal
import subprocess
import time

from kit import config as kit_cfg
from kit.app import App, run_app

_STRING_KEYS = frozenset((
    "rtsp_url", "ai_ws_url", "alsa_capture", "alsa_playback",
    "listen_addr", "auth_token", "stun_urls", "turn_url",
    "turn_username", "turn_credential",
))
_INT_KEYS = frozenset(("max_peers",))
_BOOL_KEYS = frozenset(("disable_audio",))
_READY_TIMEOUT_SEC = 10.0


def _resolve_manifest_id(app_dir: str, fallback: str) -> str:
    manifest = kit_cfg.load_manifest(app_dir)
    mid = manifest.get("id")
    return mid if isinstance(mid, str) and mid else fallback


class WebRTCIntercomApp(App):
    id = _resolve_manifest_id(os.path.dirname(os.path.abspath(__file__)), "webrtc-intercom-demo")
    name = "WebRTC Intercom Demo"
    owns_loop = True
    needs_frames = False
    needs_model = False

    rtsp_url = "rtsp://127.0.0.1:5554/live/1"
    ai_ws_url = "ws://127.0.0.1:8125/ws/ai/results/v2"
    alsa_capture = "ai_asr_vqe"
    alsa_playback = "hw:CARD=rockchiprv1126b,DEV=0"
    listen_addr = "127.0.0.1:8095"
    auth_token = ""
    stun_urls = ""
    turn_url = ""
    turn_username = ""
    turn_credential = ""
    max_peers = 4
    disable_audio = False

    def setup(self, config):
        super().setup(config or {})
        self._proc = None
        self._bound_addr = ""
        self._app_dir = os.path.dirname(os.path.abspath(__file__))
        self.id = _resolve_manifest_id(self._app_dir, self.id)
        self._data_dir = os.path.join(kit_cfg.appdata_root(), self.id)
        self._extra = self._load_extra_config()

    def _load_extra_config(self) -> dict:
        path = os.path.join(self._data_dir, "webrtc.json")
        if not os.path.exists(path):
            return {}
        try:
            with open(path, encoding="utf-8") as fh:
                data = json.load(fh)
        except (OSError, ValueError) as exc:
            raise ValueError(f"failed to load {path}: {exc.__class__.__name__}") from None
        if not isinstance(data, dict):
            raise ValueError(f"invalid override file {path}: expected JSON object")
        for key, value in data.items():
            if key in _STRING_KEYS:
                if not isinstance(value, str):
                    raise ValueError(f"invalid override {key!r} in {path}: expected string")
            elif key in _INT_KEYS:
                if isinstance(value, bool) or not isinstance(value, int):
                    raise ValueError(f"invalid override {key!r} in {path}: expected integer")
            elif key in _BOOL_KEYS:
                if not isinstance(value, bool):
                    raise ValueError(f"invalid override {key!r} in {path}: expected boolean")
            else:
                raise ValueError(f"unknown override key {key!r} in {path}")
        return data

    def _binary_path(self) -> str:
        # Package-root "run" is preserved as mode 0755 by market/appmgr/installer.py.
        return os.path.join(self._app_dir, "run")

    def _pick(self, key: str, fallback):
        return self._extra[key] if key in self._extra else fallback

    def _build_command(self, ready_fd: int):
        binary = self._binary_path()
        if not os.path.isfile(binary):
            raise FileNotFoundError(
                f"missing static ARM64 binary at {binary}; build with `make stage-app-wrapper`"
            )
        if not os.access(binary, os.X_OK):
            raise PermissionError(f"binary at {binary} is not executable (mode 0755 required)")

        argv = [
            binary,
            "--listen", str(self._pick("listen_addr", self.listen_addr)),
            "--rtsp-url", str(self._pick("rtsp_url", self.rtsp_url)),
            "--ai-ws-url", str(self._pick("ai_ws_url", self.ai_ws_url)),
            "--alsa-capture", str(self._pick("alsa_capture", self.alsa_capture)),
            "--alsa-playback", str(self._pick("alsa_playback", self.alsa_playback)),
            "--max-peers", str(int(self._pick("max_peers", self.max_peers))),
            "--ready-fd", str(ready_fd),
        ]
        if bool(self._pick("disable_audio", self.disable_audio)):
            argv.append("--disable-audio")
        stun = str(self._pick("stun_urls", self.stun_urls)).strip()
        if stun:
            argv.extend(["--stun", stun])
        turn = str(self._pick("turn_url", self.turn_url)).strip()
        if turn:
            argv.extend(["--turn", turn])
        turn_user = str(self._pick("turn_username", self.turn_username)).strip()
        if turn_user:
            argv.extend(["--turn-username", turn_user])

        env = os.environ.copy()
        env.pop("WEBRTC_AUTH_TOKEN", None)
        env.pop("WEBRTC_TURN_CREDENTIAL", None)
        token = str(self._pick("auth_token", self.auth_token)).strip()
        if token:
            env["WEBRTC_AUTH_TOKEN"] = token
        turn_cred = str(self._pick("turn_credential", self.turn_credential)).strip()
        if turn_cred:
            env["WEBRTC_TURN_CREDENTIAL"] = turn_cred
        return argv, env

    def prepare_runtime(self):
        """Start child and complete --ready-fd handshake before kit signals READY."""
        r_fd, w_fd = os.pipe()
        try:
            argv, env = self._build_command(w_fd)
            self._proc = subprocess.Popen(argv, env=env, pass_fds=(w_fd,))
        except BaseException:
            os.close(r_fd)
            os.close(w_fd)
            raise
        os.close(w_fd)

        try:
            payload = self._read_ready_handshake(r_fd, self._proc)
            if payload.get("pid") != self._proc.pid or not payload.get("addr"):
                raise RuntimeError("webrtc-intercom readiness payload did not match child process")
            self._bound_addr = str(payload["addr"])
        except BaseException:
            self._terminate_child()
            raise
        finally:
            os.close(r_fd)

    def _read_ready_handshake(self, r_fd: int, proc: subprocess.Popen) -> dict:
        buf = bytearray()
        deadline = time.monotonic() + _READY_TIMEOUT_SEC
        while True:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise TimeoutError(f"webrtc-intercom did not report readiness within {_READY_TIMEOUT_SEC}s")
            ready, _, _ = select.select([r_fd], [], [], min(0.25, remaining))
            if ready:
                chunk = os.read(r_fd, 4096)
                if not chunk:
                    break
                buf.extend(chunk)
                if b"\n" in buf or len(buf) >= 4096:
                    break
            elif proc.poll() is not None:
                raise RuntimeError(f"webrtc-intercom exited during startup with code {proc.returncode}")

        line = bytes(buf).split(b"\n", 1)[0].decode("utf-8", errors="replace").strip()
        if not line:
            rc = proc.poll()
            raise RuntimeError(f"webrtc-intercom closed readiness pipe without payload (rc={rc})")
        try:
            parsed = json.loads(line)
        except ValueError as exc:
            raise RuntimeError(f"invalid readiness JSON from webrtc-intercom: {exc}") from None
        if not isinstance(parsed, dict):
            raise RuntimeError("readiness payload must be a JSON object")
        return parsed

    def run(self):
        if self._proc is None:
            self.prepare_runtime()
        while True:
            self.tick()
            rc = self._proc.poll()
            if rc is not None:
                raise RuntimeError(f"webrtc-intercom exited unexpectedly with code {rc}")
            time.sleep(0.5)

    def _terminate_child(self):
        proc = getattr(self, "_proc", None)
        self._proc = None
        if proc is None or proc.poll() is not None:
            return
        try:
            proc.send_signal(signal.SIGTERM)
            proc.wait(timeout=6.0)
        except subprocess.TimeoutExpired:
            try:
                proc.kill()
                proc.wait(timeout=2.0)
            except (OSError, subprocess.TimeoutExpired):
                pass
        except OSError:
            pass

    def finish(self):
        try:
            self._terminate_child()
        finally:
            super().finish()


if __name__ == "__main__":
    run_app(WebRTCIntercomApp())
