#!/usr/bin/env python3
"""clip-search -- English CLIP semantic search over camera captures, fully on-board.

Chain:
  camera sub-stream (kit frames, ffmpeg)
    -> every `capture_interval` seconds: CLIP preprocess (short-side 224 +
       center crop) -> NPU image tower (RKNN) -> L2-normalized 512d
    -> usearch flat IP index + JPEG thumbnail + timestamp in appdata
  Web UI (LAN, stdlib http.server):
    English sentence -> pure-python CLIP BPE -> NPU text tower -> cosine top-k
    -> thumbnails + time + similarity. Live preview = latest frame JPEG.

NPU discipline (same as face-recognition/open-vocabulary): the frame loop owns
every inference; HTTP search requests are posted to a queue and serviced
between frames, the handler blocks on a Future.

Run on device (via App Center; manual debug):
    python3 -m kit.run /userdata/local/apps/clip-search --sink ws --port 8124
"""
from __future__ import annotations

import json
import os
import queue
import threading
import time
import traceback

import cv2
import numpy as np

from kit import config as kit_cfg
from kit.app import App, run_app

from clip_tokenizer import ClipTokenizer
from model_contracts import load_scheduled_model
from search_server import SearchServer
from vecstore import VecStore

CLIP_MEAN = np.array([0.48145466, 0.4578275, 0.40821073], dtype=np.float32)
CLIP_STD = np.array([0.26862954, 0.26130258, 0.27577711], dtype=np.float32)


def l2(x):
    x = np.asarray(x, dtype=np.float32).reshape(-1)
    n = float(np.linalg.norm(x))
    return x / n if n > 1e-8 else x


def clip_preprocess(rgb: np.ndarray) -> np.ndarray:
    """Standard CLIP eval preprocess: short side -> 224 (bicubic), center crop."""
    h, w = rgb.shape[:2]
    scale = 224.0 / min(h, w)
    nw, nh = max(224, round(w * scale)), max(224, round(h * scale))
    resized = cv2.resize(rgb, (nw, nh), interpolation=cv2.INTER_CUBIC)
    left = (nw - 224) // 2
    top = (nh - 224) // 2
    crop = resized[top:top + 224, left:left + 224]
    return np.ascontiguousarray(crop, dtype=np.uint8)


class ClipSearchApp(App):
    id = "clip-search"
    name = "CLIP Semantic Search"
    owns_loop = True
    input_size = 224
    model_frame = "cpu"          # need original pixels for thumbs + CLIP crop

    # config-bound (manifest config_schema keys; live unless noted)
    capture_enabled = True
    capture_interval = 3.0
    db_capacity = 5000
    top_k = 5
    preview_fps = 1.0
    ui_port = 8230               # apply: restart

    def _load_model(self, path):
        return load_scheduled_model(path)

    # ---------------- setup ----------------
    def setup(self, config):
        super().setup(config)
        app_dir = kit_cfg.app_dir_of(self)
        self._tokenizer = ClipTokenizer(os.path.join(app_dir, "tokenizer"))
        data_root = os.path.join(kit_cfg.appdata_root(), self.id)
        self._store = VecStore(data_root, capacity=self.db_capacity)
        self._thumbs = os.path.join(data_root, "thumbs")
        os.makedirs(self._thumbs, exist_ok=True)
        self._search_q: queue.Queue = queue.Queue()
        self._capture_req = False
        self._latest_jpg = None
        self._latest_lock = threading.Lock()
        self._t0 = time.time()
        self._captures = 0
        self._searches = 0
        self._image_searches = 0
        self._last_search_ms = 0.0
        self._last_capture_ms = 0.0
        self._last_err = ""
        self._ui = SearchServer(self, port=self.ui_port,
                                ui_path=os.path.join(app_dir, "searchui.html"))
        self._ui.start()
        print(f"[{self.id}] ready: store={self._store.count()} captures, "
              f"interval={self.capture_interval}s, ui_port={self.ui_port}",
              flush=True)

    def on_params_changed(self, changed):
        if "db_capacity" in changed:
            self._store.set_capacity(self.db_capacity)
        if "ui_port" in changed:
            # apply:restart in schema; appmgr restarts us. If a live change
            # slips through, rebind defensively.
            try:
                self._ui.stop()
                self._ui = SearchServer(self, port=self.ui_port,
                                        ui_path=os.path.join(
                                            kit_cfg.app_dir_of(self), "searchui.html"))
                self._ui.start()
            except Exception as e:
                self._last_err = f"ui rebind: {e}"

    # ---------------- HTTP ops (called from server threads) ----------------
    def submit_search(self, text, k, fut):
        self._search_q.put(("text", text, k, fut, time.monotonic()))

    def submit_search_image(self, rgb, k, fut):
        """rgb: decoded query image in RGB (HTTP thread already did BGR2RGB).
        Encoding runs on the frame loop like text search (NPU discipline)."""
        self._search_q.put(("image", rgb, k, fut, time.monotonic()))

    def find_similar(self, vid=None, thumb=None, k=5):
        """Zero-encode similarity: reuse the stored vector, no NPU needed.
        Returns None when the record does not exist (HTTP 404)."""
        store = self._store
        with store.lock:
            if vid is None and thumb:
                vid = store.id_by_thumb(thumb)
            if vid is None or vid not in store.meta:
                return None
            vec = store.get_vector(vid)
            if vec is None:
                return None
            hits = store.search(vec, k)
            rec = dict(store.meta[vid])
            count = store.count()
        self._image_searches += 1
        return {"ok": True, "query": f"similar:#{vid}", "similar_to": rec,
                "count": count, "encode_ms": 0.0, "wait_ms": 0.0,
                "results": hits}

    def request_capture(self):
        self._capture_req = True

    def clear_db(self):
        self._store.clear()
        for f in os.listdir(self._thumbs):
            try:
                os.remove(os.path.join(self._thumbs, f))
            except OSError:
                pass
        self._captures = 0

    def stats(self):
        return {
            "ok": True, "app": self.id, "captures": self._store.count(),
            "capacity": self._store.capacity,
            "capture_interval": self.capture_interval,
            "capture_enabled": self.capture_enabled,
            "top_k": self.top_k, "searches": self._searches,
            "image_searches": self._image_searches,
            "last_search_ms": self._last_search_ms,
            "last_capture_ms": self._last_capture_ms,
            "uptime_sec": round(time.time() - self._t0, 1),
            "last_err": self._last_err,
        }

    def latest_jpeg(self):
        with self._latest_lock:
            return self._latest_jpg

    def thumb_path(self, name):
        return self._store.thumb_path(name)

    # ---------------- inference helpers (loop thread only) ----------------
    def _encode_image(self, rgb):
        crop = clip_preprocess(rgb)
        out = self.models.image_encoder.infer(crop[None])[0]
        return l2(out)

    def _service_searches(self, budget=2):
        done = 0
        while done < budget:
            try:
                kind, payload, k, fut, t_sub = self._search_q.get_nowait()
            except queue.Empty:
                break
            if fut.cancelled():
                continue
            t0 = time.monotonic()
            try:
                if kind == "image":
                    # payload is RGB (converted in the HTTP handler)
                    crop = clip_preprocess(payload)
                    out = self.models.image_encoder.infer(crop[None])[0]
                    query, truncated = "[uploaded image]", False
                else:
                    ids, truncated = self._tokenizer.encode_search(payload)
                    out = self.models.text_encoder.infer(ids)[0]
                    query = payload
                qv = l2(out)
                hits = self._store.search(qv, k)
                self._searches += 1
                if kind == "image":
                    self._image_searches += 1
                self._last_search_ms = round((time.monotonic() - t0) * 1000, 1)
                fut.set_result({
                    "ok": True, "query": query, "truncated": truncated,
                    "count": self._store.count(),
                    "encode_ms": self._last_search_ms,
                    "wait_ms": round((t0 - t_sub) * 1000, 1),
                    "results": hits,
                })
            except Exception as e:
                self._last_err = f"search: {e}"
                if not fut.done():
                    fut.set_exception(e)
            done += 1

    def _do_capture(self, frame):
        t0 = time.monotonic()
        rgb = frame.data
        feat = self._encode_image(rgb)
        ts = time.time()
        name = f"{int(ts * 1000)}.jpg"
        thumb = cv2.resize(rgb, (320, 240), interpolation=cv2.INTER_AREA)
        # frame.data is RGB; cv2.imencode expects BGR (fix blue-tint bug 12-15)
        thumb = cv2.cvtColor(thumb, cv2.COLOR_RGB2BGR)
        ok, buf = cv2.imencode(".jpg", thumb, [cv2.IMWRITE_JPEG_QUALITY, 80])
        if ok:
            with open(os.path.join(self._thumbs, name), "wb") as f:
                f.write(buf.tobytes())
        _, evicted = self._store.add(feat, ts, name, frame.w, frame.h)
        # evicted thumbs cleanup: names not in meta anymore
        if evicted:
            live = {r["thumb"] for r in self._store.meta.values()}
            for f in os.listdir(self._thumbs):
                if f not in live:
                    try:
                        os.remove(os.path.join(self._thumbs, f))
                    except OSError:
                        pass
        self._captures += 1
        self._last_capture_ms = round((time.monotonic() - t0) * 1000, 1)

    # ---------------- main loop ----------------
    def _warm_up(self, frame):
        # Kit default warms models[0] with a letterbox; use the real CLIP crop.
        try:
            crop = clip_preprocess(frame.data)
            self.models.image_encoder.infer(crop[None])
        except Exception as e:
            print(f"[{self.id}] image warm-up skipped ({e})", flush=True)

    def run(self):
        # pre-warm text tower so the first UI query is fast
        try:
            ids, _ = self._tokenizer.encode_search("a photo")
            self.models.text_encoder.infer(ids)
        except Exception as e:
            print(f"[{self.id}] text warm-up skipped ({e})", flush=True)
        next_cap = 0.0
        next_prev = 0.0
        next_emit = 0.0
        next_save = time.monotonic() + 60.0
        for frame in self.frames():
            now = time.monotonic()
            self._service_searches()
            if now >= next_prev:
                next_prev = now + 1.0 / max(0.2, min(5.0, float(self.preview_fps)))
                try:
                    small = cv2.resize(frame.data, (480, 360),
                                       interpolation=cv2.INTER_AREA)
                    # frame.data is RGB; cv2.imencode expects BGR (fix blue-tint bug 12-15)
                    small = cv2.cvtColor(small, cv2.COLOR_RGB2BGR)
                    ok, buf = cv2.imencode(".jpg", small,
                                           [cv2.IMWRITE_JPEG_QUALITY, 70])
                    if ok:
                        with self._latest_lock:
                            self._latest_jpg = buf.tobytes()
                except Exception:
                    pass
            if self._capture_req or (self.capture_enabled and now >= next_cap):
                self._capture_req = False
                next_cap = now + max(0.5, float(self.capture_interval))
                try:
                    self._do_capture(frame)
                except Exception as e:
                    self._last_err = f"capture: {e}"
                    print(f"[{self.id}] capture error: {e}", flush=True)
            if now >= next_save:
                next_save = now + 60.0
                try:
                    self._store.save()
                except Exception as e:
                    self._last_err = f"save: {e}"
            if now >= next_emit:
                next_emit = now + 1.0
                self.emit([], frame.pts, results=[], extra={
                    "captures": self._store.count(),
                    "capture_interval": self.capture_interval,
                    "searches": self._searches,
                    "image_searches": self._image_searches,
                    "last_capture_ms": self._last_capture_ms,
                    "last_search_ms": self._last_search_ms,
                    "ui_port": self.ui_port,
                    "last_err": self._last_err,
                })

    def finish(self):
        try:
            self._store.save()
        except Exception:
            pass
        try:
            self._ui.stop()
        except Exception:
            pass
        super().finish()


if __name__ == "__main__":
    run_app(ClipSearchApp())
