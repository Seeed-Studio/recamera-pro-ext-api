# supervision-count

People-flow supervision console for reCamera Pro: directed line-crossing
IN/OUT counting + zone dwell heatmap, fully on-board.

- Detection: YOLOv8n (`yolo8n_rawhead_int8.rknn`, same artifact as
  yolo-detector/retail-vision) on the scheduled NPU lane; official
  `kit.runtime.postprocess.detect.postprocess`.
- Tracking / counting: official `kit.logic.tracker.Tracker` +
  `kit.logic.zones.LineCounter` / `ZoneCounter` (no third-party wheels).
- Dwell: wall-clock seconds per track inside the zone (motion-independent),
  accumulated into a 32px heatmap grid (log-normalized JET overlay).
- Console: LAN web UI on port **8241** (manifest `webui` → App Center launch
  button). MJPEG live overlay + 1s stat cards; `/api/stats`, `/api/health`,
  `/snapshot.jpg`.
- Persistence: counts / dwell totals / heat saved to appdata every 30s and on
  shutdown; restored on start when the geometry is unchanged.
- Config (App Center panel, live): `confidence`, `stream_fps`, `entry_line`
  (directional), `count_zone`; `ui_port` applies on restart. Editing the
  line/zone resets counters (old crossings refer to the old geometry).

Default geometry: line a=(0.88,0.6)→b=(0.12,0.6) with IN on the downward
crossing; zone = lower band [[0.1,0.62],[0.9,0.62],[0.9,0.98],[0.1,0.98]].

Recommended board setup: 720p sub-stream (`[video.1]` 1280x720 in
rkipc.ini) for a sharp console image; the app also runs on 640x480.

Note: the red timestamp/OSD text visible in the stream is burned in by the
camera firmware (rkipc), not by this app.
