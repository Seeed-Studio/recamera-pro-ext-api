"""
qrdecode.py -- app-bundled robust CPU QR decoder (qrcode-reader 0.1.9).

0.1.9: primary backend = zxing-cpp (bundled official aarch64 wheel, declared
in manifest python.wheels and expanded offline by appmgr into the per-release
site-packages). Measured on the customer board (RV1126B, 4K broker frames):

    WeChat tiled full scan (0.1.8)   ~3.07 s   misses small codes per-pass
    WeChat single full-4K pass       ~2.38 s
    zxing-cpp full-4K pass           ~0.22-0.38 s   finds ALL codes (160px+)
    zxing-cpp @1280 downscale        ~0.02-0.07 s   finds ALL codes (160px+)

Strategy hooks used by app.py 0.1.9:
    decode_fast(frame)  -> global scan at FAST_LONG (1280) long side, quads
                           mapped back to full-frame px (~15-30 fps on board)
    decode_full(frame)  -> full-resolution global scan (small-code discovery,
                           periodic verification; ~0.3 s on board)
    decode(frame)       -> raw decode at the given resolution (ROI crops)

WeChatQRCode remains as a FALLBACK backend (models/wechat) when zxingcpp is
not importable, with the exact 0.1.8 behaviour (isolated worker + tiled scan).

Reliability fixes kept from 0.2.2/0.1.8 (both backends):
  1. All crash / respawn / recovery diagnostics go to STDOUT (appmgr captures
     stdout into logs/app.log; stderr is dropped).
  2. Crash respawn has exponential backoff when the child dies repeatedly.
  3. Wedged-worker health probe: after EMPTY_PROBE_N consecutive empty results
     a bundled synthetic QR is decoded through the SAME worker; probe fails ->
     kill + respawn + re-probe, all logged.
  4. fork() children restore default SIGTERM/SIGINT/SIGHUP disposition (kit's
     _GracefulStop handlers must not surface as fake decode crashes).

Output shape (one dict per successfully decoded, non-empty code):
    {"text": <decoded string>, "quad": [[x,y], [x,y], [x,y], [x,y]]}
"""
from __future__ import annotations

import importlib.util
import json
import multiprocessing
import os
import signal
import struct
import sys
import time
import traceback
from typing import Any, Dict, List, Optional

import cv2
import numpy as np

_WECHAT_FILES = ("detect.prototxt", "detect.caffemodel",
                 "sr.prototxt", "sr.caffemodel")

_ISOLATE_DEFAULT = os.environ.get("QR_ISOLATE", "1") != "0"
_WORKER_TIMEOUT = float(os.environ.get("QR_WORKER_TIMEOUT", "10"))

# -- health probe tuning ---------------------------------------------------- #
EMPTY_PROBE_N = int(os.environ.get("QR_EMPTY_PROBE_N", "25"))
PROBE_COOLDOWN = float(os.environ.get("QR_PROBE_COOLDOWN", "5"))
PROBE_TIMEOUT = float(os.environ.get("QR_PROBE_TIMEOUT", "4"))
BACKOFF_WINDOW = 60.0     # count crashes inside this window for backoff
BACKOFF_MAX = 20.0        # cap respawn delay (s)

# -- 0.1.9 fast tier --------------------------------------------------------- #
FAST_LONG = int(os.environ.get("QR_FAST_LONG", "1280"))


def _zxing_available() -> bool:
    try:
        return importlib.util.find_spec("zxingcpp") is not None
    except (ImportError, ValueError):
        return False


def _log(msg: str) -> None:
    # stdout, NOT stderr: appmgr only captures stdout into logs/app.log.
    print("[qrdecode] %s" % msg, file=sys.stdout, flush=True)


def _zxing_decode(img: np.ndarray, try_invert: bool = True) -> List[Dict[str, Any]]:
    """zxing-cpp multi-QR read + center-proximity dedup (downscale passes can
    report the same physical code twice). Quads in the INPUT image's pixels.

    0.1.11: try_invert is a per-call flag. The inverted pass doubles full-res
    cost (board: 455 ms -> ~280 ms with invert off, 7/7 codes kept) and is
    only worth its cost on the cheap fast/ROI tiers. The full-res global
    scan passes try_invert=False (dark-on-light codes; inverted white-on-black
    codes are still covered by the fast tier + WeChat fallback).
    """
    import zxingcpp
    rs = zxingcpp.read_barcodes(
        img, formats=zxingcpp.BarcodeFormat.QRCode,
        try_rotate=True, try_downscale=True, try_invert=try_invert)
    out: List[Dict[str, Any]] = []
    centers: List[tuple] = []
    for r in rs:
        if not (r.valid and r.text):
            continue
        p = r.position
        quad = [[float(p.top_left.x), float(p.top_left.y)],
                [float(p.top_right.x), float(p.top_right.y)],
                [float(p.bottom_right.x), float(p.bottom_right.y)],
                [float(p.bottom_left.x), float(p.bottom_left.y)]]
        xs = [q[0] for q in quad]
        ys = [q[1] for q in quad]
        cx = (min(xs) + max(xs)) / 2.0
        cy = (min(ys) + max(ys)) / 2.0
        size = max(max(xs) - min(xs), max(ys) - min(ys), 1.0)
        dup = False
        for mcx, mcy, ms in centers:
            if ((cx - mcx) ** 2 + (cy - mcy) ** 2) ** 0.5 < 0.6 * max(size, ms):
                dup = True
                break
        if not dup:
            centers.append((cx, cy, size))
            out.append({"text": r.text,
                        "quad": [[int(round(x)), int(round(y))]
                                 for x, y in quad]})
    return out


def _worker(conn, backend: str, paths: List[str]) -> None:
    """Child process: decode frames off `conn` until the parent goes away."""
    try:
        import resource
        resource.setrlimit(resource.RLIMIT_CORE, (0, 0))
    except Exception:
        pass

    # fork() inherits kit's SIGTERM/SIGINT handlers, which RAISE _GracefulStop
    # (a BaseException) inside whatever syscall the child happens to be in.
    # The child has no graceful shutdown to perform; restore default
    # disposition so SIGTERM just kills it silently.
    for _sig in (signal.SIGTERM, signal.SIGINT, signal.SIGHUP):
        try:
            signal.signal(_sig, signal.SIG_DFL)
        except (OSError, ValueError):
            pass

    keep = {0, 1, 2, conn.fileno()}
    try:
        for name in os.listdir("/proc/self/fd"):
            fd = int(name)
            if fd not in keep:
                try:
                    os.close(fd)
                except OSError:
                    pass
    except OSError:
        pass

    det = None
    if backend == "zxing":
        try:
            import zxingcpp  # noqa: F401  (presence check; decode re-imports)
        except Exception:
            _log("worker: zxingcpp import FAILED: %s" % traceback.format_exc()
                 .strip().splitlines()[-1])
            os._exit(3)
    else:
        try:
            det = cv2.wechat_qrcode.WeChatQRCode(*paths)
        except Exception:
            _log("worker: WeChatQRCode init FAILED: %s" % traceback.format_exc()
                 .strip().splitlines()[-1])
            os._exit(3)

    err_count = 0
    while True:
        try:
            blob = conn.recv_bytes()
        except (EOFError, OSError):
            break
        except BaseException:
            # Stray kit stop signals (_GracefulStop) inherited via fork():
            # die silently instead of printing a bogus traceback.
            os._exit(0)
        if len(blob) < 16:
            break
        # 0.1.11: header gained a flags word (bit0 = try_invert).
        h, w, c, flags = struct.unpack("<IIII", blob[:16])
        frame = np.frombuffer(blob, dtype=np.uint8, offset=16).reshape(h, w, c)
        out: List[Dict[str, Any]] = []
        try:
            if backend == "zxing":
                out = _zxing_decode(frame, try_invert=bool(flags & 1))
            else:
                texts, points = det.detectAndDecode(frame)
                for text, quad in zip(texts, points):
                    if text:
                        out.append({"text": text,
                                    "quad": QrDecoder._quad(quad)})
        except cv2.error:
            out = []
        except BaseException as exc:
            if not isinstance(exc, Exception):
                os._exit(0)  # _GracefulStop / KeyboardInterrupt: silent exit
            err_count += 1
            if err_count <= 3:
                _log("worker: decode exception #%d: %s"
                     % (err_count, traceback.format_exc().strip()
                        .splitlines()[-1]))
            out = []
        try:
            conn.send_bytes(json.dumps(out).encode())
        except (BrokenPipeError, OSError):
            break
    os._exit(0)


class _IsolatedWorker:
    """Fork-per-life wrapper around a native QR backend (zxing-cpp or WeChat).

    `decode()` never raises and never lets a native SIGSEGV reach the caller.
    Adds: stdout diagnostics, crash backoff, and a synthetic-QR health probe
    that detects and rebuilds a wedged (alive-but-always-empty) worker.
    """

    def __init__(self, backend: str, paths: List[str],
                 timeout: float = _WORKER_TIMEOUT,
                 health_img: Optional[np.ndarray] = None):
        self._backend = backend
        self._paths = list(paths)
        self._timeout = timeout
        self._ctx = multiprocessing.get_context("fork")
        self._proc = None
        self._conn = None
        self.crashes = 0
        self.rebuilds = 0
        self._crash_times: List[float] = []
        self._empty_streak = 0
        self._last_probe = 0.0
        self._health_img = health_img
        # NOTE: never construct a native detector in the parent and let fork()
        # inherit it -- OpenCV dnn state does not survive fork (kit comment).

    # -- process lifecycle -------------------------------------------------- #
    def _reap(self) -> None:
        conn, proc = self._conn, self._proc
        self._conn = self._proc = None
        if conn is not None:
            try:
                conn.close()
            except OSError:
                pass
        if proc is not None:
            if proc.is_alive():
                try:
                    proc.terminate()
                except OSError:
                    pass
            proc.join(2)
            try:
                proc.close()
            except Exception:
                pass

    def _spawn(self) -> None:
        parent, child = self._ctx.Pipe(duplex=True)
        proc = self._ctx.Process(target=_worker,
                                 args=(child, self._backend, self._paths),
                                 daemon=True)
        proc.start()
        child.close()
        self._proc, self._conn = proc, parent

    def _backoff_sleep(self) -> None:
        now = time.monotonic()
        self._crash_times = [t for t in self._crash_times
                             if now - t <= BACKOFF_WINDOW]
        self._crash_times.append(now)
        n = len(self._crash_times)
        if n >= 4:
            delay = min(2.0 ** (n - 3), BACKOFF_MAX)
            _log("crash #%d within %.0fs -- backoff %.1fs before respawn"
                 % (n, BACKOFF_WINDOW, delay))
            time.sleep(delay)

    def _send_recv(self, frame: np.ndarray, timeout: float, flags: int = 1):
        frame = np.ascontiguousarray(frame)
        h, w = frame.shape[:2]
        c = frame.shape[2] if frame.ndim == 3 else 1
        self._conn.send_bytes(struct.pack("<IIII", h, w, c, flags) + frame.tobytes())
        if not self._conn.poll(timeout):
            raise TimeoutError("qr worker wedged (poll timeout)")
        return json.loads(self._conn.recv_bytes().decode())

    # -- health probe -------------------------------------------------------- #
    def _probe_worker(self) -> bool:
        """Decode the synthetic QR through the CURRENT worker. True=healthy."""
        if self._health_img is None:
            return True  # no probe asset: cannot judge, assume healthy
        try:
            out = self._send_recv(self._health_img, PROBE_TIMEOUT)
            return bool(out)
        except Exception:
            return False

    def _health_check(self) -> None:
        now = time.monotonic()
        self._last_probe = now
        if self._proc is None or not self._proc.is_alive():
            self._reap()
            self._spawn()
        if self._probe_worker():
            _log("health probe OK after %d empty frames (worker healthy, "
                 "scene empty)" % self._empty_streak)
            self._empty_streak = 0
            return
        # Wedged: alive but returns [] even for a known-good synthetic QR.
        self.rebuilds += 1
        _log("health probe FAILED -- worker wedged, rebuilding (#%d)"
             % self.rebuilds)
        self._reap()
        self._spawn()
        if self._probe_worker():
            _log("worker rebuilt OK -- decode recovered")
        else:
            _log("worker rebuilt but probe STILL fails (models/scene issue?)")
        self._empty_streak = 0

    # -- public --------------------------------------------------------------- #
    def decode(self, frame: np.ndarray, flags: int = 1) -> List[Dict[str, Any]]:
        if self._proc is None or not self._proc.is_alive():
            self._reap()
            self._backoff_sleep()
            self._spawn()
        try:
            out = self._send_recv(frame, self._timeout, flags)
        except Exception:
            # Child segfaulted mid-decode (or hung): drop this frame, respawn
            # on the next one. This is the whole point of the isolation.
            self.crashes += 1
            _log("native decoder died (absorbed crash #%d), respawning worker"
                 % self.crashes)
            self._reap()
            return []
        if out:
            self._empty_streak = 0
            return out
        self._empty_streak += 1
        if (self._health_img is not None
                and self._empty_streak >= EMPTY_PROBE_N
                and time.monotonic() - self._last_probe >= PROBE_COOLDOWN):
            self._health_check()
        return []

    def close(self) -> None:
        self._reap()


# Backwards-compatible alias (0.1.8 name).
_IsolatedWeChat = _IsolatedWorker


class QrDecoder:
    """Multi-QR decoder over RGB/BGR uint8 frames.

    Backend priority (0.1.9): zxing-cpp (bundled wheel) > cv2.QRCodeDetector
    (if the build has it) > WeChatQRCode (models/wechat, 0.1.8 behaviour).
    `model_dir` is only consulted for the WeChatQRCode fallback backend.
    `health_path` (optional) points at a small synthetic QR image used to
    probe a wedged isolated worker (see module docstring).
    """

    def __init__(self, model_dir: Optional[str] = None,
                 isolate: Optional[bool] = None,
                 health_path: Optional[str] = None) -> None:
        health_img = None
        if health_path and os.path.isfile(health_path):
            try:
                health_img = cv2.imread(health_path)
            except Exception:
                health_img = None
        if isolate is None:
            isolate = _ISOLATE_DEFAULT
        if _zxing_available():
            if isolate:
                self.backend = "zxing-isolated"
                self._det = _IsolatedWorker("zxing", [],
                                            health_img=health_img)
            else:
                self.backend = "zxing"
                self._det = None
            _log("backend=zxing-cpp (fast tier long side %d)" % FAST_LONG)
        elif hasattr(cv2, "QRCodeDetector"):
            self.backend = "builtin"
            self._det = cv2.QRCodeDetector()
        elif hasattr(cv2, "wechat_qrcode") and hasattr(cv2.wechat_qrcode,
                                                       "WeChatQRCode"):
            paths = self._wechat_paths(model_dir)
            if isolate:
                self.backend = "wechat-isolated"
                self._det = _IsolatedWorker("wechat", paths,
                                            health_img=health_img)
            else:
                self.backend = "wechat"
                self._det = cv2.wechat_qrcode.WeChatQRCode(*paths)
            _log("backend=wechat (zxingcpp unavailable -- fallback)")
        else:
            raise RuntimeError(
                "cv2 has no QR backend (need zxingcpp, QRCodeDetector "
                "or wechat_qrcode)")
        if health_img is None and health_path:
            _log("health probe asset missing (%s) -- probe disabled"
                 % health_path)

    @staticmethod
    def _wechat_paths(model_dir: Optional[str]) -> List[str]:
        if not model_dir:
            raise RuntimeError(
                "wechat_qrcode backend requires model_dir with "
                + ", ".join(_WECHAT_FILES))
        paths = [os.path.join(model_dir, n) for n in _WECHAT_FILES]
        missing = [p for p in paths if not os.path.isfile(p)]
        if missing:
            raise RuntimeError(f"missing WeChat QR model files: {missing}")
        return paths

    # -- 0.1.9 two-tier global scans ---------------------------------------- #
    def decode_fast(self, frame: np.ndarray) -> List[Dict[str, Any]]:
        """Global scan at FAST_LONG downscale; quads in FULL-FRAME px.

        zxing-cpp: ~0.02-0.07 s on the board at 4K->1280, still finds 160px
        codes, motion blur and rotation. WeChat fallback: legacy tiled scan.
        """
        if frame is None or getattr(frame, "size", 0) == 0:
            return []
        if self.backend in ("wechat", "wechat-isolated", "builtin"):
            return self.decode_tiled(frame)
        h, w = frame.shape[:2]
        long_side = max(w, h)
        if long_side > FAST_LONG:
            sc = FAST_LONG / float(long_side)
            # 0.1.11: INTER_LINEAR, not INTER_AREA -- board-measured 58 vs
            # 89 ms for 4K->1280 with identical detections (6/7 real codes).
            small = cv2.resize(frame, (max(1, int(round(w * sc))),
                                       max(1, int(round(h * sc)))),
                               interpolation=cv2.INTER_LINEAR)
        else:
            sc = 1.0
            small = frame
        out = self.decode(small)
        if sc != 1.0:
            inv = 1.0 / sc
            for r in out:
                r["quad"] = [[round(x * inv, 1), round(y * inv, 1)]
                             for x, y in r["quad"]]
        return out

    def decode_full(self, frame: np.ndarray) -> List[Dict[str, Any]]:
        """Full-resolution global scan (small-code discovery / verification).

        zxing-cpp: ONE pass (~0.3 s on board) finds every code the 0.1.8
        4-tile WeChat scan (~3 s) found, and more. WeChat fallback: tiles.
        """
        if frame is None or getattr(frame, "size", 0) == 0:
            return []
        if self.backend in ("wechat", "wechat-isolated", "builtin"):
            return self.decode_tiled(frame)
        # 0.1.11: skip the inverted pass at full resolution (board: 455 ->
        # ~280 ms, 7/7 codes kept). try_downscale stays ON -- it is what
        # finds the small codes (no_downscale variant missed 2/7).
        return self.decode(frame, full=True)

    # -- tiled full-frame scan (WeChat fallback, 0.2.2 multi-code fix) ------- #
    TILE_LONG = 1920

    def decode_tiled(self, frame: np.ndarray) -> List[Dict[str, Any]]:
        """Full-frame multi-code scan: 2x2 overlapping tiles, merged quads.

        Only used by the WeChat/builtin fallback backends (the CNN detector
        internally downscales and small codes vanish in a single whole-frame
        pass). zxing-cpp does not need tiling. Quad coordinates are mapped
        back to FULL-FRAME pixels; duplicates merged by center proximity.
        """
        if frame is None or getattr(frame, "size", 0) == 0:
            return []
        h, w = frame.shape[:2]
        if max(w, h) <= 640:
            return self.decode(frame)   # tiny frame: tiling adds nothing
        tw, th = w // 2, h // 2
        ovx, ovy = tw // 8, th // 8
        merged: List[Dict[str, Any]] = []
        centers: List[tuple] = []
        for oy in (0, h - th):
            for ox in (0, w - tw):
                x0, y0 = max(0, ox - ovx), max(0, oy - ovy)
                x1, y1 = min(w, ox + tw + ovx), min(h, oy + th + ovy)
                tile = frame[y0:y1, x0:x1]
                sc = self.TILE_LONG / float(tile.shape[1])
                if abs(sc - 1.0) > 0.05:
                    tile = cv2.resize(
                        tile, None, fx=sc, fy=sc,
                        interpolation=cv2.INTER_LINEAR if sc > 1
                        else cv2.INTER_AREA)
                else:
                    sc = 1.0
                for r in self.decode(tile):
                    quad = [[round(x / sc + x0, 1), round(y / sc + y0, 1)]
                            for x, y in r["quad"]]
                    xs = [p[0] for p in quad]
                    ys = [p[1] for p in quad]
                    cx = (min(xs) + max(xs)) / 2.0
                    cy = (min(ys) + max(ys)) / 2.0
                    size = max(max(xs) - min(xs), max(ys) - min(ys), 1.0)
                    dup = False
                    for mcx, mcy, ms in centers:
                        d = ((cx - mcx) ** 2 + (cy - mcy) ** 2) ** 0.5
                        if d < 0.75 * max(size, ms):
                            dup = True
                            break
                    if not dup:
                        centers.append((cx, cy, size))
                        merged.append({"text": r["text"], "quad": quad})
        return merged

    # -- decode ----------------------------------------------------------- #
    def decode(self, frame: np.ndarray, full: bool = False) -> List[Dict[str, Any]]:
        """Decode at the given resolution. `full=True` marks a full-resolution
        global scan (0.1.11: zxing skips the costly inverted pass there)."""
        if frame is None or getattr(frame, "size", 0) == 0:
            return []
        if self.backend == "builtin":
            return self._decode_builtin(frame)
        if self.backend == "zxing-isolated":
            return self._det.decode(frame, flags=0 if full else 1)
        if self.backend == "zxing":
            try:
                return _zxing_decode(frame, try_invert=not full)
            except Exception:
                return []
        if self.backend == "wechat-isolated":
            return self._det.decode(frame)
        return self._decode_wechat(frame)

    @property
    def crashes(self) -> int:
        return getattr(self._det, "crashes", 0)

    @property
    def rebuilds(self) -> int:
        return getattr(self._det, "rebuilds", 0)

    def close(self) -> None:
        closer = getattr(self._det, "close", None)
        if closer is not None:
            closer()

    def _decode_builtin(self, frame: np.ndarray) -> List[Dict[str, Any]]:
        try:
            ok, infos, points, _straight = self._det.detectAndDecodeMulti(frame)
        except cv2.error:
            return []
        if not ok or points is None:
            return []
        out: List[Dict[str, Any]] = []
        for text, quad in zip(infos, points):
            if not text:
                continue
            out.append({"text": text, "quad": self._quad(quad)})
        return out

    def _decode_wechat(self, frame: np.ndarray) -> List[Dict[str, Any]]:
        try:
            texts, points = self._det.detectAndDecode(frame)
        except cv2.error:
            return []
        out: List[Dict[str, Any]] = []
        for text, quad in zip(texts, points):
            if not text:
                continue
            out.append({"text": text, "quad": self._quad(quad)})
        return out

    @staticmethod
    def _quad(quad: Any) -> List[List[int]]:
        pts = np.asarray(quad, dtype=float).reshape(-1, 2)
        return [[int(round(x)), int(round(y))] for x, y in pts]
