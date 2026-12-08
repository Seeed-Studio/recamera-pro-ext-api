#!/usr/bin/env python3
"""
qrcode-reader -- CPU-only reCamera Pro app (no NPU model).

v0.1.11: de-globalized re-confirmation. Board evidence (qr-0111 probe A):
the real scene has a 56 px code @4K that the 1280 fast tier cannot see, so
its `verified` age only reset on full-res GLOBAL scans -> the unconfirmed
ladder forced a global fast scan EVERY frame (>0.6 s) and a global full-res
scan every ~1.5 s (>1.5 s): 4.3-4.8 fps with 455-866 ms spikes. Fix: a
full-resolution ROI crop decode IS full-res evidence for that target, so
ROI hits now set verified=True; the global full-res scan is reserved for
discovery (nothing held / new-code cadence FULLRES_EVERY_SEC=5 s / ROI miss
streaks). Anti-ghost ceiling unchanged: a hallucinated ROI hit decodes empty
on its next full-res crop, so it still dies within VERIFY_MAX_SEC (2.5 s).
Also: ROI round-robin budget 50->25 ms (7 codes spread over ~2 frames, each
re-verified every ~0.1 s), fast cadence 3->5 frames, fast-tier resize
INTER_AREA->INTER_LINEAR (89->58 ms on board, same detections), full-res
scan try_invert=False (455->~280 ms on board, 7/7 codes kept).

v0.1.10: ROI-first tracking hot path. While held targets track healthy,
EACH frame decodes ONLY the velocity-predicted ROI crops (~5-15 ms/frame);
the 1280 global fast scan drops to every FAST_SCAN_EVERY_N (3) frames, on
ROI miss streaks, when nothing is held, or when a hold needs re-confirmation;
the full-resolution global scan drops to every FULLRES_EVERY_SEC (3.0 s).
Velocity extrapolation raised to ROI_LOOKAHEAD (0.30 s) to compensate the
detect+display chain latency. Target: >=15 fps tracking update rate.
Anti-ghost semantics preserved: ROI-only hits never self-verify forever --
the cadenced global fast scan + periodic full-res scan carry the verified
ceiling, so a ghost box is still cleared within VERIFY_MAX_SEC (2.5 s).

v0.1.9: speed + moving-target lock. Primary decoder = zxing-cpp (bundled
wheel). Per-frame global scan at 1280 downscale (~0.02-0.07 s on board vs
~3 s for the 0.1.8 WeChat tiled scan) + velocity-predicted full-res ROI
recovery + periodic full-resolution global scan (~0.3 s) for small-code
discovery.

v0.1.8: capture is hard-wired to 4K through the official frame broker;
the "capture resolution" config item and all RTSP paths are removed.

Frame path
----------
The official R1 frame broker (`/run/recamera/frame.sock`, kit FrameSource).
The firmware's rkipc now runs the 4K pipeline, so the broker delivers
3840x2160 NV12 (~30 fps) for every subscription; kit converts NV12 -> RGB
via RGA. No resolution config and no go2rtc/ffmpeg detour: the app always
consumes the broker stream and adapts to frame.w/frame.h.

Moving-target stability (0.1.10 ROI-first hot path + velocity ROI + hold)
-----------------------------------------------------------------------
0.1.8 measured on the customer board: WeChat tiled full scan ~3.07 s, and
VERIFY_EVERY_SEC forced it every 1.2 s even while ROI-tracking, so BOTH
single- and multi-code scenes updated at ~0.3 fps; a moving code lost its
ROI and fell back to the 3 s scan (stale frame + motion blur -> miss).
0.1.9 replaced the hot path with zxing-cpp; 0.1.10 makes tracking ROI-first:
  * ROI-ONLY hot frames while tracking healthy: decode just the predicted
    ROI crops of held targets (round-robin within a per-frame time budget,
    crops downscaled to ROI_LONG so big codes stay cheap);
  * global fast scan at 1280 long side every FAST_SCAN_EVERY_N (3) frames,
    on ROI miss streaks, when nothing is held (discovery mode: every frame),
    or when a hold is unconfirmed > CONFIRM_FAST_SEC; hits verify holds;
  * full-resolution global scan (~0.3 s) when nothing is held, after 2
    consecutive ROI misses, every FULLRES_EVERY_SEC (3.0 s) while tracking,
    or when a hold is unconfirmed > CONFIRM_FULL_SEC (anti-ghost ceiling:
    ghosts still die within VERIFY_MAX_SEC = 2.5 s);
  * every decoded text keeps its quad for HOLD_SEC (1.0 s) so the overlay
    box does not flicker, and recording dedup still sees only fresh codes.
WeChatQRCode remains as an automatic fallback (0.1.8 behaviour) if the
zxing-cpp wheel is unavailable.

If the broker stream ends or stalls (socket down / rkipc restarting) the
app clears the overlay and reopens the broker with bounded backoff
instead of crash-looping.

v0.2.3 (kept in 0.1.8): frozen-box fix. Decode (~1-1.5 s at 4K) used to
run INSIDE the frame loop, back-pressuring the source so the overlay kept
re-drawing boxes from one stale picture, and stream faults escalated into
an UNCAUGHT EINTERNAL(7) TransportError crash loop (both measured on
device, diag031/diag033). Fix: (1) a background pump thread drains frames
continuously and keeps only the NEWEST one (single slot), so decoding can
never block the source and the decoded image is always current; (2) a
stall watchdog (no frame for FRAME_GAP_SEC, or FIRST_FRAME_TIMEOUT for the
cold start) clears the overlay and rebuilds the source; (3) every stream
error -- including the official broker's EINTERNAL -- is caught, clears
boxes, and backs off into a reopen instead of killing the process.

Run on device (no root / no NPU needed):

    python3 -m kit.run /userdata/local/apps/qrcode-reader --sink stdout
"""
import json
import os
import threading
import time
import urllib.request

import cv2
import numpy as np

from kit.app import App, run_app
from kit.logic.recording import request_configured_recording
# App-bundled robust decoder (kit is firmware-owned and NOT shipped per app;
# qrdecode.py adds stdout diagnostics, crash backoff and a wedged-worker
# health probe -- the two 0.2.0 field defects).
from qrdecode import QrDecoder
from kit.adapters.frame_source import open_frame_source

# Bundled data files (the WeChat QR model dir) are resolved against the app's
# own install dir, not the cwd.
_here = os.path.dirname(os.path.abspath(__file__))

HOLD_SEC = 1.0          # keep last quad this long after a fresh decode
ROI_PAD = 0.6           # ROI padding as a fraction of the quad bbox size
ROI_MIN = 256           # minimum ROI side (px) for the WeChat detector
ROI_MAX_TARGETS = 8     # decode ALL held ROIs per frame (0.2.2: was 2, which
                        # starved multi-code scenes -- only 2 of N codes got
                        # refreshed between full scans)
ROI_MISS_FULL_SCAN = 2  # consecutive ROI misses before a full-frame scan
# 0.1.9 velocity prediction: expand/push the ROI along the tracked motion.
# 0.1.10 (④): lookahead raised 0.15 -> 0.30 s (tuned on the synthetic moving
# sequence, 0.25-0.35 band) to compensate detect+display chain latency.
ROI_LOOKAHEAD = 0.30    # seconds of velocity extrapolation for the ROI center
ROI_VEL_PAD = 0.25      # extra pad = |v| * ROI_VEL_PAD (px per px/s)
VEL_SMOOTH = 0.5        # EMA weight for velocity updates
VEL_MAX = 2000.0        # px/s velocity clamp (re-checked for 0.30 s lookahead:
                        # max push 600 px, covered by speed-growing pad)
# 0.1.10 (①): ROI-first hot path. While tracking healthy, each frame decodes
# ONLY predicted ROI crops; the global fast scan runs every N frames / on
# miss streaks / when nothing is held / when a hold needs re-confirmation.
FAST_SCAN_EVERY_N = 5   # global fast-scan cadence while ROI-tracking healthy
                        # (0.1.11 r2: 3->4->5; ROI re-verification no longer
                        # needs the fast tier, it is a new-large-code discovery
                        # aid; ~0.3 s discovery latency at 15+ fps)
CONFIRM_FAST_SEC = 0.6  # unconfirmed hold age -> force a global fast scan
CONFIRM_FULL_SEC = 1.5  # unconfirmed hold age -> force a full-res scan
                        # (0.1.11: backstop only -- full-res ROI hits verify,
                        # so the ladder rarely fires while tracking healthy)
ROI_BUDGET_SEC = 0.025  # per-frame total ROI decode budget (multi-code).
                        # 0.1.11 r2: 50->35->25 ms; round-robin spreads 7 codes
                        # over ~2 frames (~0.1 s per-target re-verify, ceiling
                        # 2.5 s). Board r1: 35 ms budget still decoded 6/7
                        # (~49 ms hot frames); 25 ms decodes ~4 -> ~33 ms.
ROI_LONG = 640          # downscale cap for ROI crops (quad mapped back)
FULLRES_EVERY_SEC = 5.0  # 0.1.11 r2: periodic full-res DISCOVERY scan 3->4->5 s
                        # (small codes invisible to fast are found here; the
                        # per-target full-res ROI re-verify carries the ceiling;
                        # board spike ~0.55 s, 5 s cadence keeps overhead ~11%)
# Anti-ghost: a hold must be re-confirmed by a FULL-FRAME scan periodically.
# 0.1.9: the per-frame fast tier IS a full-frame (downscaled) scan, so
# verification is continuous; the ceiling below only drops zombie holds.
VERIFY_EVERY_SEC = 1.2  # (legacy WeChat path) force full scan at this staleness
VERIFY_MAX_SEC = 2.5    # drop holds unconfirmed by full scan for this long
MAX_HOLDS = 8           # track up to this many codes (even with same text)
# 0.2.3 pump/stall tuning (kept for the broker path). FIRST_FRAME_TIMEOUT
# covers broker/rkipc cold-start warmup; FRAME_GAP_SEC is the max inter-
# frame silence tolerated once the stream has produced frames (the pump
# drains at the DECODER's rate -- ~1 fps at 4K -- so gaps are normal).
FIRST_FRAME_TIMEOUT = 25.0
FRAME_GAP_SEC = 6.0
# 0.1.7 SenseCAP Indicator forwarding: same text at most once per this window.
INDICATOR_DEDUP_SEC = 60.0
INDICATOR_TIMEOUT_SEC = 1.0


class _FramePump:
    """Drain the kit frame iterator in a background thread; keep ONE frame.

    Single-slot latest-frame queue: when the producer (ext broker)
    outruns the consumer (QR decode, 0.2-1.5 s/frame), intermediate frames
    are DROPPED, never queued. This decouples capture from decode so the
    pipe/socket never back-pressures the source -- the 0.2.2 stale-frame
    root cause -- and the decode thread always sees the newest picture.

    Any exception from the underlying iterator (TransportError, EINTERNAL,
    _GracefulStop, ...) is captured, not raised: the main loop reads it via
    `error_text()` and rebuilds the source instead of dying.
    """

    def __init__(self, app):
        self._app = app
        self._cond = threading.Condition()
        self._frame = None
        self._seq = 0
        self._err = None
        self._closed = False
        self._stop = False
        self.started = time.monotonic()
        self.last_arrival = None
        self.dropped = 0
        self._thread = threading.Thread(target=self._run, daemon=True,
                                        name="qr-frame-pump")
        self._thread.start()

    def _run(self):
        try:
            for frame in self._app.frames():
                with self._cond:
                    if self._stop:
                        break
                    if self._frame is not None:
                        self.dropped += 1
                    self._frame = frame
                    self._seq += 1
                    self.last_arrival = time.monotonic()
                    self._cond.notify_all()
        except BaseException as exc:   # TransportError / _GracefulStop / ...
            with self._cond:
                self._err = exc
        finally:
            with self._cond:
                self._closed = True
                self._cond.notify_all()

    def next(self, last_seq, timeout=0.5):
        """Block until a frame newer than `last_seq` exists.

        Returns (frame, seq), or None on timeout/closure. Because only the
        newest frame is kept, a slow consumer skips the backlog automatically.
        """
        deadline = time.monotonic() + timeout
        with self._cond:
            while self._seq == last_seq:
                if self._closed or self._stop:
                    return None
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    return None
                self._cond.wait(remaining)
            if self._stop:
                return None
            return self._frame, self._seq

    @property
    def closed(self):
        with self._cond:
            return self._closed

    def idle_sec(self):
        """Seconds since the last frame arrived (or since pump start)."""
        with self._cond:
            ref = self.last_arrival if self.last_arrival else self.started
            return time.monotonic() - ref

    def error_text(self):
        with self._cond:
            if self._err is None:
                return "EOF/stall"
            return "%s: %s" % (type(self._err).__name__, self._err)

    def stop(self):
        """Flag shutdown, unblock the producer, and reap the thread."""
        with self._cond:
            self._stop = True
            self._cond.notify_all()
        try:
            self._app._rt.get("src").close()   # EOF the blocking read
        except Exception:
            pass
        self._thread.join(timeout=3.0)


class QrcodeReaderApp(App):
    id = "qrcode-reader"
    name = "QR Code Reader"
    owns_loop = True             # explicit new shape: run() drives self.frames()
    needs_model = False          # CPU-only: no RKNN model, no letterbox, no infer

    def setup(self, config):
        super().setup(config or {})
        # Bundled CPU model files for the WeChatQRCode backend (the firmware's
        # slim cv2 lacks QRCodeDetector). Ignored if a QRCodeDetector build is
        # present. models/ ships inside the app package (build.py includes it).
        # These are Caffe files for the ARM cores -- NOT NPU models, which is
        # why they are not declared in the manifest `models[]`.
        model_dir = os.path.join(_here, "models", "wechat")
        self._decoder = QrDecoder(
            model_dir=model_dir,
            health_path=os.path.join(_here, "models", "qr_health.png"))
        # Holds are a LIST, not a text-keyed dict: the A4 size chart carries
        # several codes with identical text, and a dict collapsed them into
        # one jumping box (0.2.0 ghost defect #2).
        self._held = []          # [{text, quad, seen, verified, vx, vy}]
        self._roi_miss = 0
        self._last_pts = None
        self._last_fullres = 0.0   # 0.1.9: last full-resolution global scan
        self._frame_n = 0          # 0.1.10: decode counter (fast-scan cadence)
        self._roi_rr = 0           # 0.1.10: round-robin start for ROI budget
        self._last_ms = 0.0        # 0.1.10: last _decode_frame wall time (ms)
        # 0.1.7: text -> monotonic time of last Indicator forward (dedup).
        self._indicator_last = {}

    # -- broker source recovery ------------------------------------------- #
    def _fallback_official(self):
        """Reopen the official broker source after a stream fault.

        frames() reads rt["src"] lazily at iteration time and finish()
        closes whatever rt["src"] holds, so swapping here is safe. With the
        4K rkipc pipeline the broker always delivers 3840x2160 NV12.
        """
        rt = self._rt
        old = rt.get("src")
        rt["src"] = open_frame_source(url=rt["url"], prefer=rt["source"],
                                      input_size=0)
        if old is not None:
            try:
                old.close()
            except Exception:
                pass

    # -- two-stage decode -------------------------------------------------- #
    @staticmethod
    def _roi_crop(arr, quad, vel=(0.0, 0.0)):
        """Padded, clamped ROI around a quad; returns (crop, ox, oy) or None.

        0.1.9: the box is pushed along the tracked velocity (ROI_LOOKAHEAD)
        and the pad grows with speed (ROI_VEL_PAD), so a moving code stays
        inside the crop even when the fast tier missed it this frame.
        """
        try:
            xs = [float(p[0]) for p in quad]
            ys = [float(p[1]) for p in quad]
        except (TypeError, ValueError, IndexError):
            return None
        h, w = arr.shape[:2]
        x0, x1 = min(xs), max(xs)
        y0, y1 = min(ys), max(ys)
        vx, vy = vel
        dx, dy = vx * ROI_LOOKAHEAD, vy * ROI_LOOKAHEAD
        x0 += dx; x1 += dx; y0 += dy; y1 += dy
        pad = (ROI_PAD * max(x1 - x0, y1 - y0, 1.0)
               + max(abs(vx), abs(vy)) * ROI_VEL_PAD)
        x0 = int(max(0, x0 - pad)); x1 = int(min(w, x1 + pad))
        y0 = int(max(0, y0 - pad)); y1 = int(min(h, y1 + pad))
        # enforce a minimum side so the detector still has enough pixels
        if x1 - x0 < ROI_MIN:
            grow = (ROI_MIN - (x1 - x0)) // 2 + 1
            x0 = max(0, x0 - grow); x1 = min(w, x1 + grow)
        if y1 - y0 < ROI_MIN:
            grow = (ROI_MIN - (y1 - y0)) // 2 + 1
            y0 = max(0, y0 - grow); y1 = min(h, y1 + grow)
        if x1 - x0 < 32 or y1 - y0 < 32:
            return None
        return np.ascontiguousarray(arr[y0:y1, x0:x1]), x0, y0

    @staticmethod
    def _center_size(quad):
        xs = [float(p[0]) for p in quad]
        ys = [float(p[1]) for p in quad]
        cx = (min(xs) + max(xs)) / 2.0
        cy = (min(ys) + max(ys)) / 2.0
        size = max(max(xs) - min(xs), max(ys) - min(ys), 1.0)
        return cx, cy, size

    def _match_hold(self, text, quad):
        """Nearest hold with same text within 0.75x its size (IoU-lite)."""
        cx, cy, size = self._center_size(quad)
        best, best_d = None, float("inf")
        for h in self._held:
            if h["text"] != text:
                continue
            hx, hy, hs = self._center_size(h["quad"])
            d = ((cx - hx) ** 2 + (cy - hy) ** 2) ** 0.5
            if d < 0.75 * max(size, hs) and d < best_d:
                best, best_d = h, d
        return best

    def _absorb(self, r, now, verified):
        t = str(r.get("text", ""))
        if not t:
            return
        h = self._match_hold(t, r["quad"])
        if h is None:
            if len(self._held) < MAX_HOLDS:
                # 0.1.10: ROI-only newcomers get a grace start (verified=now).
                # 0.1.11: their own full-res ROI crops keep re-confirming them;
                # a hallucination decodes empty next crop and dies <=2.5 s
                # (VERIFY_MAX_SEC). Global scans remain as discovery/backstop.
                self._held.append({"text": t, "quad": r["quad"],
                                   "seen": now, "verified": now,
                                   "vx": 0.0, "vy": 0.0})
        else:
            # 0.1.9: velocity estimate (EMA-smoothed) for ROI prediction.
            hx, hy, _hs = self._center_size(h["quad"])
            cx, cy, _sz = self._center_size(r["quad"])
            dt = now - h["seen"]
            if dt > 0.02:
                nvx = max(-VEL_MAX, min(VEL_MAX, (cx - hx) / dt))
                nvy = max(-VEL_MAX, min(VEL_MAX, (cy - hy) / dt))
                h["vx"] = VEL_SMOOTH * h.get("vx", 0.0) + (1 - VEL_SMOOTH) * nvx
                h["vy"] = VEL_SMOOTH * h.get("vy", 0.0) + (1 - VEL_SMOOTH) * nvy
            h["quad"] = r["quad"]
            h["seen"] = now
            if verified:
                h["verified"] = now

    @staticmethod
    def _same_code(a, b):
        """Center-proximity duplicate test (independent of text)."""
        ax, ay, asz = QrcodeReaderApp._center_size(a["quad"])
        bx, by, bsz = QrcodeReaderApp._center_size(b["quad"])
        return ((ax - bx) ** 2 + (ay - by) ** 2) ** 0.5 < 0.6 * max(asz, bsz)

    def _decode_frame(self, frame):
        now = time.monotonic()
        t0 = now
        arr = frame.data
        self._frame_n += 1
        # Expire stale holds: no decode for HOLD_SEC, or no FULL-FRAME
        # confirmation for VERIFY_MAX_SEC (anti-hallucination ceiling).
        self._held = [h for h in self._held
                      if now - h["seen"] <= HOLD_SEC
                      and now - h["verified"] <= VERIFY_MAX_SEC]
        zx = self._decoder.backend in ("zxing", "zxing-isolated")
        results = []
        # 0.1.10 ①: ROI-first hot path. Global scans are cadenced, not
        # per-frame, while tracking is healthy. The unconfirmed-age ladder
        # (CONFIRM_FAST_SEC -> CONFIRM_FULL_SEC) carries the anti-ghost
        # ceiling that the per-frame fast scan used to provide in 0.1.9.
        unconf = max((now - h["verified"] for h in self._held), default=0.0)
        need_full = (not self._held
                     or self._roi_miss >= ROI_MISS_FULL_SCAN
                     or now - self._last_fullres >= FULLRES_EVERY_SEC
                     or unconf > CONFIRM_FULL_SEC)
        need_fast = (need_full
                     or self._frame_n % FAST_SCAN_EVERY_N == 0
                     or unconf > CONFIRM_FAST_SEC)
        fast = []
        if need_fast:
            # 1) global fast scan (1280 tier for zxing; legacy tiled scan
            #    for the WeChat fallback). Global hits verify their holds.
            fast = self._decoder.decode_fast(arr)
            for r in fast:
                self._absorb(r, now, verified=True)
            results.extend(fast)
        # 2) velocity-predicted ROI tier. On fast-scan frames only held
        #    targets the fast tier missed; on ROI-only hot frames ALL held
        #    targets, round-robin within the per-frame time budget.
        if self._held:
            if fast:
                targets = [h for h in self._held[:ROI_MAX_TARGETS]
                           if not any(self._match_hold(r["text"], r["quad"]) is h
                                      for r in fast)]
            else:
                targets = list(self._held[:ROI_MAX_TARGETS])
                k = self._roi_rr % len(targets)
                targets = targets[k:] + targets[:k]
            roi_hits = []
            spent = 0.0
            for h in targets:
                if spent > ROI_BUDGET_SEC:
                    break   # budget: remaining targets refresh next frame
                crop = self._roi_crop(arr, h["quad"],
                                      (h.get("vx", 0.0), h.get("vy", 0.0)))
                if crop is None:
                    continue
                roi, ox, oy = crop
                sc = 1.0
                long_side = max(roi.shape[0], roi.shape[1])
                if long_side > ROI_LONG:
                    sc = ROI_LONG / float(long_side)
                    roi = cv2.resize(
                        roi, (max(1, int(round(roi.shape[1] * sc))),
                              max(1, int(round(roi.shape[0] * sc)))),
                        interpolation=cv2.INTER_AREA)
                t1 = time.monotonic()
                hits = self._decoder.decode(roi)
                spent += time.monotonic() - t1
                for r in hits:
                    r = dict(r)
                    r["quad"] = [[float(x) / sc + ox, float(y) / sc + oy]
                                 for x, y in r["quad"]]
                    roi_hits.append(r)
            self._roi_rr += 1
            if roi_hits:
                self._roi_miss = 0
                for r in roi_hits:
                    # 0.1.11: a full-resolution ROI crop decode IS full-res
                    # evidence for THIS target (real pixels at its location,
                    # checksum-verified text). It re-confirms the hold without
                    # a global scan -- the qr-0110 small-code trap. A ghost
                    # (hallucinated) hit decodes empty on its next crop, so
                    # `verified` goes stale and the ceiling still clears it.
                    self._absorb(r, now, verified=True)
                results.extend(roi_hits)
            elif targets:
                self._roi_miss += 1
        else:
            self._roi_miss = 0
        # 3) full-resolution global scan: discovery when nothing is held,
        #    after repeated ROI misses, periodically while tracking, or to
        #    re-confirm an ageing unverified hold (anti-ghost ladder).
        #    (WeChat fallback: decode_fast already WAS the tiled full scan.)
        if need_full:
            self._last_fullres = now
            self._roi_miss = 0
            if zx:
                for r in self._decoder.decode_full(arr):
                    self._absorb(r, now, verified=True)
                    if not any(self._same_code(r, x) for x in results):
                        results.append(r)
        # 4) keep the published `results` covering every held code so the
        #    recording dedup sees a stable in-view set (0.1.9 behaviour:
        #    the per-frame fast scan made results ~= holds every frame).
        for h in self._held:
            if not any(self._same_code(h, x) for x in results):
                results.append({"text": h["text"], "quad": h["quad"]})
        self._last_ms = (time.monotonic() - t0) * 1000.0
        return results

    # -- main loop ---------------------------------------------------------- #
    def _announce_frame_size(self, w, h):
        """Deterministically publish the frame reference size (0.2.4).

        kit's emit() only calls sink.set_frame_size() when self._cur_frame
        is set, but that attribute lives in the frames() generator, which
        the 0.2.3 _FramePump drains on a BACKGROUND thread: by the time this
        (decode) thread emits, the generator has long resumed and cleared
        _cur_frame, so the sink never learns the frame size and every WS
        payload lacks `frame` -- the /appcenter overlay then hides all
        boxes ("应用结果缺少帧宽高"). Announce the size explicitly via the
        public ResultSink API before each emit. Dims are constant for the
        broker source (4K), so a racing pump-side set_frame_size with
        another frame is harmless.
        """
        if not (w and h):
            return
        self._frame_wh = (int(w), int(h))
        sink = (self._rt or {}).get("sink")
        if sink is not None:
            try:
                sink.set_frame_size(int(w), int(h))
            except Exception:
                pass

    def _clear_overlay(self):
        """Drop all holds and publish an empty snapshot.

        Called whenever the frame stream ends (EOF / socket timeout): without
        this the front-end keeps the LAST payload's boxes forever while the
        live preview keeps playing -- the 0.2.0 ghost box.
        """
        self._held = []
        self._roi_miss = 0
        self._roi_rr = 0
        try:
            pts = self._last_pts if self._last_pts is not None \
                else time.monotonic()
            wh = getattr(self, "_frame_wh", None)
            if wh:
                self._announce_frame_size(*wh)
            self.emit([], pts, results=[])
        except Exception:
            pass

    def run(self):
        """Pump-driven main loop (0.2.3).

        A background _FramePump drains self.frames() continuously and keeps
        only the newest frame, so decode latency can never back-pressure the
        source (the 0.2.2 stale/frozen-frame root cause). EOF, stall and ANY
        transport exception (incl. the official broker's EINTERNAL that used
        to kill the process) clear the overlay and rebuild the source with
        bounded backoff; the process itself never dies from stream faults.
        """
        fails = 0
        while not self._stop_flag:
            pump = _FramePump(self)
            self._pump = pump   # for stats logging in _process
            n, last_seq = 0, 0
            try:
                while not self._stop_flag:
                    got = pump.next(last_seq, timeout=0.5)
                    if got is not None:
                        frame, last_seq = got
                        n += 1
                        self._process(frame)
                        continue
                    if pump.closed:
                        break
                    # No new frame yet. Broker/rkipc cold start can take a
                    # few seconds; once frames flowed, a FRAME_GAP_SEC
                    # silence means the source is wedged.
                    limit = FIRST_FRAME_TIMEOUT if n == 0 else FRAME_GAP_SEC
                    if pump.idle_sec() > limit:
                        break
            finally:
                pump.stop()
            if self._stop_flag:
                break
            # Stream ended (EOF / stall / transport error). Clear the overlay
            # FIRST so no ghost box survives the recovery window.
            print("[app:%s] stream cycle ended after %d frames (%s, dropped "
                  "%d); rebuilding source" % (self.id, n, pump.error_text(),
                                               pump.dropped), flush=True)
            self._clear_overlay()
            fails += 1
            # Broker retry with bounded backoff; never crash-loop.
            time.sleep(min(2.0 * fails, 10.0))
            self._fallback_official()

    # -- SenseCAP Indicator forwarding (0.1.7) ------------------------------ #
    def _forward_indicator(self, text):
        """Fire-and-forget POST of a decoded text to the SenseCAP Indicator.

        No-op when indicator_url is empty (default = 0.1.6 behaviour). The
        same text is forwarded at most once per INDICATOR_DEDUP_SEC. The POST
        runs in a daemon thread with a 1 s timeout; ANY failure is logged and
        swallowed here so detection/recording can never be affected.
        """
        try:
            url = str(self.config.get("indicator_url", "") or "").strip()
            if not url or not text:
                return
            now = time.monotonic()
            last = self._indicator_last.get(text)
            if last is not None and now - last < INDICATOR_DEDUP_SEC:
                return
            self._indicator_last[text] = now
            if len(self._indicator_last) > 64:
                self._indicator_last = {
                    t: ts for t, ts in self._indicator_last.items()
                    if now - ts < INDICATOR_DEDUP_SEC}
            threading.Thread(target=self._post_indicator, args=(url, text),
                             daemon=True, name="qr-indicator-post").start()
        except Exception as exc:
            print("[app:%s] indicator forward skipped: %s" % (self.id, exc),
                  flush=True)

    def _post_indicator(self, url, text):
        """Background worker: POST {"text": ..., "ts": epoch} as JSON.

        stdlib urllib only (no requests on the device). Never raises.
        """
        try:
            body = json.dumps({"text": text, "ts": int(time.time())})
            req = urllib.request.Request(
                url, data=body.encode("utf-8"),
                headers={"Content-Type": "application/json"}, method="POST")
            with urllib.request.urlopen(
                    req, timeout=INDICATOR_TIMEOUT_SEC) as resp:
                resp.read()
            print("[app:%s] indicator forwarded text=%r -> %s"
                  % (self.id, text[:64], url), flush=True)
        except Exception as exc:
            print("[app:%s] indicator POST failed (%s): %s"
                  % (self.id, url, exc), flush=True)

    def _process(self, frame):
        self._last_pts = frame.pts
        # 0.2.4: announce BEFORE decode/emit so even the first published
        # payload carries frame{width,height} for the overlay alignment gate.
        self._announce_frame_size(frame.w, frame.h)
        codes = self._decode_frame(frame)
        # Flat, overlay-friendly events -- the published contract the
        # /appcenter overlay reads is {kind, text, quad}. Held quads are
        # re-emitted so the box stays steady between slow 4K scans. One box
        # per tracked code, even when several codes share the same text.
        events = [
            {
                "kind": "qrcode",
                "text": h["text"],
                "quad": h["quad"],   # [[x,y]*4] corners in original px
            }
            for h in self._held
        ]
        # A code remaining in view is state, not another recording event.
        current_codes = {str(item.get("text", "")) for item in codes[:64]
                         if item.get("text")}
        previous_codes = getattr(self, "_recording_codes", set())
        pending = (getattr(self, "_recording_pending_codes", set()) & current_codes)
        pending |= current_codes - previous_codes
        if pending and request_configured_recording(self, "qrcode", frame.pts):
            pending.clear()
        self._recording_pending_codes = pending
        self._recording_codes = current_codes
        # 0.1.7: forward held (non-empty) texts to the SenseCAP Indicator.
        # Disabled unless indicator_url is set; dedup + background thread +
        # swallowed exceptions guarantee zero impact on the emit path.
        for ev in events:
            self._forward_indicator(ev["text"])
        self.emit(events, frame.pts, results=codes)
        # Own stats line: kit's verbose `frame#NNN dets=...` reads
        # _last_payload right when the pump thread resumes the generator,
        # which races the (slow) decode thread's emit and misleadingly shows
        # dets=0 forever. This line reflects what was actually published.
        self._proc_n = getattr(self, "_proc_n", 0) + 1
        if self._proc_n % 16 == 1:
            pump = getattr(self, "_pump", None)
            print("[app:%s] proc#%d codes=%d events=%d held=%d ms=%.0f dropped=%s"
                  % (self.id, self._proc_n, len(codes), len(events),
                     len(self._held), getattr(self, "_last_ms", 0.0),
                     pump.dropped if pump is not None else "?"), flush=True)


if __name__ == "__main__":
    run_app(QrcodeReaderApp())
