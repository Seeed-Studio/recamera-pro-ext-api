#!/usr/bin/env python3
"""supervision-count v0.2 -- block-style supervision console for reCamera Pro.

Free-form visual pipelines on the live camera, fully on-board:

  camera sub-stream (kit frames, 720p)
    -> YOLOv8n detection (official kit postprocess, scheduled NPU)
    -> PipelineEngine: detector filter -> kit.logic Tracker
       -> [analyzer]* (line_counter / zone_dwell / heatmap / speed)
       -> [annotator]* (geometry / boxes / labels / traces / heat_overlay / hud)
       -> [sink]* (console MJPEG / stats / csv / alert webhook)
    -> annotated MJPEG + stat cards + JSON pipeline editor on :8241

Every component = JSON-editable params + enabled switch + own stats card.
Five preset templates (people-flow / vehicle-count / zone-dwell / heatmap /
speed-estimate); users compose their own scenes in the web console. Config
persists to appdata/pipeline.json; component state survives hot reload when
its signature is unchanged, and restarts/reboots via pipeline_state.json.
v0.1 counts/heat are migrated once from state.json (migrate_legacy).

The manifest declares webui.port=8241 -> App Center launch button (same UX
as clip-search).

Run on device (via App Center; manual debug):
    python3 -m kit.run /userdata/local/apps/supervision-count
"""
from __future__ import annotations

import os
import time

from kit import config as kit_cfg
from kit.app import App, run_app
from kit.runtime.postprocess.detect import postprocess

from pipeline import PipelineEngine
from ui_server import UiServer


class SupervisionCountApp(App):
    id = "supervision-count"
    name = "Supervision Blocks"
    owns_loop = True
    input_size = 640
    model_frame = "cpu"          # need original pixels for the console overlay

    # config-bound (manifest config_schema; live unless noted)
    confidence = 0.25
    stream_fps = 12.0            # processing/UI frame-rate cap (live)
    ui_port = 8241               # apply: restart

    # ---------------- setup ----------------
    def setup(self, config):
        super().setup(config)
        data_root = os.path.join(kit_cfg.appdata_root(), self.id)
        os.environ["SUPERVISION_DATA_ROOT"] = data_root  # csv sink target
        self.engine = PipelineEngine(data_root)
        self.engine.set_confidence(self.confidence)
        self.engine.load_state()
        self.engine.migrate_legacy()
        self._ui = UiServer(self.engine, port=self.ui_port)
        self.engine.attach_hub(self._ui.hub)
        self._ui.start()
        st = self.engine.stats()
        print(f"[{self.id}] ready: conf={self.confidence} "
              f"stream_fps={self.stream_fps} ui_port={self.ui_port} "
              f"preset={st['preset_name']} restored in={st['in_count']} "
              f"out={st['out_count']}", flush=True)

    def on_params_changed(self, changed):
        # confidence / stream_fps are already re-bound onto self by kit.
        if "confidence" in changed:
            self.engine.set_confidence(self.confidence)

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
                det_cfg = self.engine.config["detector"]
                dets = postprocess(outs, x.info,
                                   conf_thres=0.05,
                                   iou_thres=det_cfg["iou"],
                                   input_size=self._pre_size,
                                   class_names=self.class_names)
                # engine filters classes/conf, tracks, analyzes, annotates
                # and encodes the JPEG (console sink + hub attached).
                ctx = self.engine.update(dets, frame.w, frame.h, now,
                                         frame.data)
                if ctx.jpeg:
                    self._ui.push(ctx.jpeg)
            except Exception as e:
                self.engine.err = f"loop: {e}"
                print(f"[{self.id}] loop error: {e}", flush=True)
                time.sleep(0.2)
                continue
            if now >= next_emit:
                next_emit = now + 1.0
                self.emit([], frame.pts, results=[],
                          extra=self.engine.stats())
            if now >= next_save:
                next_save = now + 30.0
                self.engine.save_state()

    def finish(self):
        try:
            self.engine.save_state()
        except Exception:
            pass
        try:
            self._ui.stop()
        except Exception:
            pass
        super().finish()


if __name__ == "__main__":
    run_app(SupervisionCountApp())
