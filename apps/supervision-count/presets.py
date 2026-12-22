"""supervision-count v0.2 -- preset pipeline configurations."""
from __future__ import annotations
import copy

PEOPLE_FLOW = {
    "detector": {"classes": [0], "conf": 0.25, "iou": 0.45},
    "tracker": {},
    "analyzers": [
        {"id": "line1", "type": "line_counter", "enabled": True, "params": {"a": [0.88, 0.6], "b": [0.12, 0.6], "in": "right"}},
        {"id": "zone1", "type": "zone_dwell", "enabled": True, "params": {"polygon": [[0.1, 0.62], [0.9, 0.62], [0.9, 0.98], [0.1, 0.98]]}},
        {"id": "heat1", "type": "heatmap", "enabled": True, "params": {"cell": 32, "polygon": [[0.1, 0.62], [0.9, 0.62], [0.9, 0.98], [0.1, 0.98]]}},
    ],
    "annotators": [
        {"id": "geom1", "type": "geometry", "enabled": True, "params": {"lines": [{"a": [0.88, 0.6], "b": [0.12, 0.6], "color": [0, 220, 255], "thickness": 2}], "polygons": [{"points": [[0.1, 0.62], [0.9, 0.62], [0.9, 0.98], [0.1, 0.98]], "color": [255, 200, 0], "thickness": 2}]}},
        {"id": "boxes1", "type": "boxes", "enabled": True, "params": {"color": [0, 220, 0], "thickness": 2}},
        {"id": "labels1", "type": "labels", "enabled": True, "params": {"color": [255, 255, 255], "include_dwell": True}},
        {"id": "hud1", "type": "hud", "enabled": True, "params": {"prefix": "people-flow"}},
    ],
    "sinks": [
        {"id": "console1", "type": "console", "enabled": True, "params": {}},
        {"id": "stats1", "type": "stats", "enabled": True, "params": {"interval": 1.0}},
    ],
}

VEHICLE_COUNT = {
    "detector": {"classes": [2, 3, 5, 7], "conf": 0.35, "iou": 0.45},
    "tracker": {},
    "analyzers": [
        {"id": "line1", "type": "line_counter", "enabled": True, "params": {"a": [0.2, 0.5], "b": [0.8, 0.5], "in": "right"}},
        {"id": "heat1", "type": "heatmap", "enabled": True, "params": {"cell": 32}},
    ],
    "annotators": [
        {"id": "geom1", "type": "geometry", "enabled": True, "params": {"lines": [{"a": [0.2, 0.5], "b": [0.8, 0.5], "color": [0, 220, 255], "thickness": 2}], "polygons": []}},
        {"id": "boxes1", "type": "boxes", "enabled": True, "params": {"color": [0, 220, 0], "thickness": 2}},
        {"id": "labels1", "type": "labels", "enabled": True, "params": {"color": [255, 255, 255], "include_dwell": False}},
        {"id": "hud1", "type": "hud", "enabled": True, "params": {"prefix": "vehicle-count"}},
    ],
    "sinks": [
        {"id": "console1", "type": "console", "enabled": True, "params": {}},
        {"id": "stats1", "type": "stats", "enabled": True, "params": {"interval": 1.0}},
    ],
}

ZONE_DWELL = {
    "detector": {"classes": [0], "conf": 0.25, "iou": 0.45},
    "tracker": {},
    "analyzers": [
        {"id": "zone1", "type": "zone_dwell", "enabled": True, "params": {"polygon": [[0.2, 0.2], [0.8, 0.2], [0.8, 0.8], [0.2, 0.8]]}},
    ],
    "annotators": [
        {"id": "geom1", "type": "geometry", "enabled": True, "params": {"lines": [], "polygons": [{"points": [[0.2, 0.2], [0.8, 0.2], [0.8, 0.8], [0.2, 0.8]], "color": [255, 200, 0], "thickness": 2}]}},
        {"id": "boxes1", "type": "boxes", "enabled": True, "params": {"color": [255, 140, 0], "thickness": 2}},
        {"id": "labels1", "type": "labels", "enabled": True, "params": {"color": [255, 255, 255], "include_dwell": True}},
        {"id": "hud1", "type": "hud", "enabled": True, "params": {"prefix": "zone-dwell"}},
    ],
    "sinks": [
        {"id": "console1", "type": "console", "enabled": True, "params": {}},
        {"id": "stats1", "type": "stats", "enabled": True, "params": {"interval": 1.0}},
    ],
}

HEATMAP = {
    "detector": {"classes": [0], "conf": 0.25, "iou": 0.45},
    "tracker": {},
    "analyzers": [
        {"id": "heat1", "type": "heatmap", "enabled": True, "params": {"cell": 32, "polygon": [[0.1, 0.62], [0.9, 0.62], [0.9, 0.98], [0.1, 0.98]]}},
    ],
    "annotators": [
        {"id": "heat_overlay1", "type": "heat_overlay", "enabled": True, "params": {"opacity": 0.55}},
        {"id": "boxes1", "type": "boxes", "enabled": True, "params": {"color": [0, 220, 0], "thickness": 2}},
        {"id": "labels1", "type": "labels", "enabled": True, "params": {"color": [255, 255, 255], "include_dwell": False}},
        {"id": "hud1", "type": "hud", "enabled": True, "params": {"prefix": "heatmap"}},
    ],
    "sinks": [
        {"id": "console1", "type": "console", "enabled": True, "params": {}},
        {"id": "stats1", "type": "stats", "enabled": True, "params": {"interval": 1.0}},
    ],
}

SPEED_ESTIMATE = {
    "detector": {"classes": [2, 3, 5, 7], "conf": 0.35, "iou": 0.45},
    "tracker": {},
    "analyzers": [
        {"id": "speed1", "type": "speed", "enabled": True, "params": {"points": [[0.25, 0.7], [0.75, 0.7], [0.9, 0.95], [0.1, 0.95]], "width_m": 25.0, "height_m": 250.0, "history_s": 0.5}},
    ],
    "annotators": [
        {"id": "geom1", "type": "geometry", "enabled": True, "params": {"lines": [], "polygons": [{"points": [[0.25, 0.7], [0.75, 0.7], [0.9, 0.95], [0.1, 0.95]], "color": [0, 220, 255], "thickness": 2}]}},
        {"id": "boxes1", "type": "boxes", "enabled": True, "params": {"color": [0, 220, 0], "thickness": 2}},
        {"id": "labels1", "type": "labels", "enabled": True, "params": {"color": [255, 255, 255], "include_dwell": False}},
        {"id": "traces1", "type": "traces", "enabled": True, "params": {"length": 30, "color": [0, 220, 255]}},
        {"id": "hud1", "type": "hud", "enabled": True, "params": {"prefix": "speed-estimate"}},
    ],
    "sinks": [
        {"id": "console1", "type": "console", "enabled": True, "params": {}},
        {"id": "stats1", "type": "stats", "enabled": True, "params": {"interval": 1.0}},
    ],
}

_PRESETS = {
    "people-flow": PEOPLE_FLOW,
    "vehicle-count": VEHICLE_COUNT,
    "zone-dwell": ZONE_DWELL,
    "heatmap": HEATMAP,
    "speed-estimate": SPEED_ESTIMATE,
}

def get_preset_config(name):
    return copy.deepcopy(_PRESETS[name])
