#!/usr/bin/env python3
"""supervision-count -- people-flow supervision console for reCamera Pro.

Line-crossing IN/OUT counting + zone dwell heatmap on the live camera,
fully on-board and App Center managed:

  camera sub-stream (kit frames, 720p after the rkipc sub-stream upgrade)
    -> YOLOv8n person detection (official kit postprocess, scheduled NPU)
    -> kit.logic Tracker (IoU + velocity, the official retail-vision tracker)
    -> LineCounter (directed crossings) + ZoneCounter (foot-point occupancy)
    -> dwell seconds + 32px heatmap accumulation (flow_core)
    -> annotated MJPEG + 1s stat cards on the LAN console (ui_server, :8241)

State (counts / dwell totals / heat) persists to appdata every 30s and on
shutdown, and survives restarts/reboots. Line/zone/confidence are editable
live in the App Center panel (config_schema); geometry edits reset counters.

The manifest declares webui.port=8241, so App Center shows a launch button
that 302-redirects to this console (same UX as clip-search).

Run on device (via App Center; manual debug):
    python3 -m kit.run /userdata/local/apps/supervision-count
"""
from __future__ import annotations

import os
import time

import cv2

from kit import config as kit_cfg
from kit.app import App, run_app
from kit.runtime.postprocess.detect import postprocess

from flow_core import FlowCore, DEFAULT_LINE, DEFAULT_ZONE
from ui_server import UiServer

PERSON_CLS = 0  # COCO 'person'


class SupervisionCountApp(App):
    id = "supervision-count"
    name = "Supervision People Flow"
    owns_loop = True
    input_size = 640
    model_frame = "cpu"          # need original pixels for the console overlay

    # config-bound (manifest config_schema; live unless noted)
    confidence = 0.25
    stream_fps = 12.0            # processing/UI frame-rate cap (live)
    ui_port = 8241               # apply: restart
    entry_line = None            # falls back to DEFAULT_LINE until drawn
    count_zone = None            # falls back to DEFAULT_ZONE until drawn

    # ---------------- setup ----------------
    def setup(self, config):
        super().setup(config)
        data_root = os.path.join(kit_cfg.appdata_root(), self.id)
        self.core = FlowCore(data_root,
                             line=self.entry_line or DEFAULT_LINE,
                             zone=self.count_zone or DEFAULT_ZONE)
        self.core.load_state()
        self._ui = UiServer(self.core, port=self.ui_port)
        self._ui.start()
        print(f"[{self.id}] ready: conf={self.confidence} "
              f"stream_fps={self.stream_fps} ui_port={self.ui_port} "
              f"restored in={self.core.line.entry_count} "
              f"out={self.core.line.exit_count}", flush=True)

    def on_params_changed(self, changed):
        # confidence / stream_fps are already re-bound onto self by kit.
        if changed & {"entry_line", "count_zone"}:
            self.core.set_geometry(self.entry_line or DEFAULT_LINE,
                                   self.count_zone or DEFAULT_ZONE)
            print(f"[{self.id}] geometry updated; counters reset", flush=True)

    # ---------------- main loop ----------------
    def run(self):
        next_proc = 0.0
        next_emit = 0.0
        next_save = time.monotonic() + 30.0
        for frame in self.frames():
            now = time.monotonic()
            # Drain the source at camera rate but only process stream_fps:
            # skipping keeps the ffmpeg pipe empty => low latency, no backlog.
            if now < next_proc:
                continue
            next_proc = now + 1.0 / max(1.0, min(30.0, float(self.stream_fps)))
            try:
                x = self.pre(frame)
                outs = self.models.det.infer(x)
                dets = postprocess(outs, x.info,
                                   conf_thres=self.confidence, iou_thres=0.45,
                                   input_size=self._pre_size,
                                   class_names=self.class_names)
                persons = [d for d in dets if d.get("cls") == PERSON_CLS]
                tracks, in_zone_ids = self.core.update(persons, frame.w,
                                                       frame.h, now)
                annotated = self.core.draw(frame.data, tracks, in_zone_ids)
                ok, jpg = cv2.imencode(
                    ".jpg", cv2.cvtColor(annotated, cv2.COLOR_RGB2BGR),
                    [cv2.IMWRITE_JPEG_QUALITY, 82])
                if ok:
                    self._ui.push(jpg.tobytes())
            except Exception as e:
                self.core.err = f"loop: {e}"
                print(f"[{self.id}] loop error: {e}", flush=True)
                time.sleep(0.2)
                continue
            if now >= next_emit:
                next_emit = now + 1.0
                self.emit([], frame.pts, results=[], extra=self.core.stats())
            if now >= next_save:
                next_save = now + 30.0
                self.core.save_state()

    def finish(self):
        try:
            self.core.save_state()
        except Exception:
            pass
        try:
            self._ui.stop()
        except Exception:
            pass
        super().finish()


if __name__ == "__main__":
    run_app(SupervisionCountApp())
