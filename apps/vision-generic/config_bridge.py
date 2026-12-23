"""Translate flat App Center config_schema inputs into normalized vb.config/1."""
from __future__ import annotations

import copy
import re
from typing import Any, Mapping

from config_checks import (
    MODEL_CATALOG,
    PROFILE_DEFAULT_MODEL,
    VEHICLE_CLASS_IDS,
    VEHICLE_CLASS_MAP,
    ConfigError,
    check_int,
    check_num,
    has_vb_config_override,
    is_valid_topic_segment,
    opt_str,
    parse_classes,
    parse_json_field,
    parse_labels,
    resolve_catalog_model_classes,
    resolve_safe_model_path,
    resolve_safe_state_dir,
    validate_advertise_host,
    validate_preview_token,
    validate_topic_root,
    verify_model_sha256,
    verify_profile_model_compatibility,
)

VB_SCHEMA = "vb.config/1"
SUPPORTED_PROFILES = (
    "esk_hub_v1", "esk_device_v1", "edge_security_v1",
    "fire_smoke_v1", "parking_counting_v1", "parking_slots_v1", "vb_default",
)
RESERVED_PROFILES: tuple[str, ...] = ()
ALL_PROFILES = SUPPORTED_PROFILES

_TOP_KEYS = frozenset((
    "schema", "device_id", "backend", "runtime", "native", "state_dir",
    "tracker", "analyzers", "mqtt", "health", "streams_file", "streams", "app", "dev",
))
_TRACKER_KEYS = frozenset((
    "enabled", "iou_threshold", "dist_threshold", "max_misses",
    "max_lost_s", "min_hits", "class_aware", "anchor",
))
_SHA256_RE = re.compile(r"^([0-9a-fA-F]{64})?$")
_STREAM_ID_RE = re.compile(r"^[A-Za-z0-9_-]{1,64}$")

__all__ = [
    "ALL_PROFILES", "ConfigError", "MODEL_CATALOG", "PROFILE_DEFAULT_MODEL",
    "RESERVED_PROFILES", "SUPPORTED_PROFILES", "VB_SCHEMA", "VEHICLE_CLASS_IDS",
    "VEHICLE_CLASS_MAP", "build_vb_config", "is_valid_topic_segment",
    "resolve_catalog_model_classes", "resolve_safe_model_path", "resolve_safe_state_dir",
    "validate_vb_config", "verify_model_sha256", "verify_profile_model_compatibility",
]


def _build_analyzers(flat: Mapping[str, Any], profile: str, conf: float) -> list[dict]:
    if parsed := parse_json_field(flat.get("analyzers_json", ""), "analyzers_json", list):
        if profile in ("parking_counting_v1", "parking_slots_v1"):
            an_name = "line_cross" if profile == "parking_counting_v1" else "slot_coverage"
            out = copy.deepcopy(parsed)
            for entry in out:
                if isinstance(entry, dict) and entry.get("name") == an_name and isinstance(entry.get("config"), dict):
                    entry["config"].setdefault("classes", list(VEHICLE_CLASS_IDS))
            return out
        return parsed
    if profile == "fire_smoke_v1":
        ws = check_int(flat.get("window_size", 8), "window_size", 1, 1024)
        mh = check_int(flat.get("min_hits", 5), "min_hits", 1, ws)
        cd = check_num(flat.get("cooldown_s", 5.0), "cooldown_s", 0.0)
        labels = parse_labels(flat.get("labels_json", ""), profile)
        default_ids = sorted(int(k) for k, v in labels.items() if v.lower() in ("fire", "smoke")) or [0, 1]
        classes = parse_classes(flat.get("classes_filter", "")) or default_ids
        return [{"name": "temporal_debounce", "config": {
            "window_size": ws, "min_hits": mh, "min_confidence": conf, "cooldown_s": cd, "classes": classes,
        }}]
    if profile == "parking_counting_v1":
        raise ConfigError("parking_counting_v1 requires analyzers_json with a line_cross analyzer")
    if profile == "parking_slots_v1":
        raise ConfigError("parking_slots_v1 requires analyzers_json with a slot_coverage analyzer")
    return []


def _validate_stream(out: dict[str, Any]) -> None:
    streams = out.get("streams")
    if not isinstance(streams, list) or not streams or not isinstance(streams[0], dict):
        raise ConfigError("streams must be a non-empty list of objects")
    sid = streams[0].get("stream_id", "")
    if not isinstance(sid, str) or not _STREAM_ID_RE.fullmatch(sid):
        raise ConfigError("streams[0].stream_id must match [A-Za-z0-9_-]{1,64}")
    opts0 = streams[0].setdefault("options", {})
    if not isinstance(opts0, dict):
        raise ConfigError("streams[0].options must be an object")
    opts0["max_fps"] = check_num(opts0.get("max_fps", 0.0), "streams[0].options.max_fps", 0.0, 120.0)
    opts0["classes_filter"] = parse_classes(opts0.get("classes_filter", []))
    analyzers = opts0.setdefault("analyzers", [])
    if not isinstance(analyzers, list):
        raise ConfigError("streams[0].options.analyzers must be a list")
    for idx, entry in enumerate(analyzers):
        if (not isinstance(entry, dict) or set(entry) != {"name", "config"}
                or not isinstance(entry["name"], str) or not entry["name"].strip()
                or not isinstance(entry["config"], dict)):
            raise ConfigError(f"analyzers[{idx}] must be {{'name': str, 'config': dict}}")


def _validate_app(out: dict[str, Any]) -> None:
    app = out["app"]
    if not isinstance(app, dict) or not isinstance(app.get("module"), str) or not app["module"].strip():
        raise ConfigError("app.module must be a non-empty string")
    app_opts = app.setdefault("options", {})
    if not isinstance(app_opts, dict):
        raise ConfigError("app.options must be an object")
    if not isinstance(app_opts.setdefault("labels", {}), dict):
        raise ConfigError("app.options.labels must be an object")
    for k, v in app_opts["labels"].items():
        if not re.fullmatch(r"[0-9]+", str(k)) or not isinstance(v, str) or not v.strip():
            raise ConfigError(f"app.options.labels: invalid entry {k!r}: {v!r}")
    out_opts = app_opts.setdefault("output", {})
    if not isinstance(out_opts, dict):
        raise ConfigError("app.options.output must be an object")
    if (profile := out_opts.setdefault("profile", "vb_default")) not in ALL_PROFILES:
        raise ConfigError(f"unknown output.profile {profile!r}")
    if profile in ("esk_hub_v1", "edge_security_v1", "parking_counting_v1") and out["tracker"].get("enabled", True) is False:
        raise ConfigError(f"{profile} requires tracker.enabled=true for positive track_id")
    out_opts["site_id"] = opt_str(out_opts, "site_id", "default-site", allow_empty=False)
    out_opts["capacity"] = check_int(out_opts.get("capacity", 50), "output.capacity", 0, 100000)
    out_opts["initial_occupancy"] = check_int(out_opts.get("initial_occupancy", 0), "output.initial_occupancy", 0, 200000)
    entry_dir = opt_str(out_opts, "entry_direction", "forward", allow_empty=False)
    if entry_dir not in ("forward", "backward"):
        raise ConfigError("output.entry_direction must be 'forward' or 'backward'")
    out_opts["entry_direction"] = entry_dir
    out_opts["unknown_after_s"] = check_num(out_opts.get("unknown_after_s", 10.0), "output.unknown_after_s", 0.5, 3600.0)
    out_opts["state_dir"] = opt_str(out_opts, "state_dir", "")
    if profile == "fire_smoke_v1":
        app_opts["labels"] = {str(k): str(v).lower() for k, v in app_opts["labels"].items()}
        deb_count = sum(1 for a in out["streams"][0]["options"]["analyzers"] if a["name"] == "temporal_debounce")
        if deb_count != 1:
            raise ConfigError(f"fire_smoke_v1 requires exactly one temporal_debounce analyzer, got {deb_count}")
    out_opts["publish_hz"] = check_num(out_opts.get("publish_hz", 1.0), "output.publish_hz", 0.1, 60.0)
    p_port = check_int(out_opts.get("preview_port", 0), "output.preview_port", 0, 65535)
    p_bind = opt_str(out_opts, "preview_bind", "127.0.0.1", allow_empty=False)
    p_token = validate_preview_token(opt_str(out_opts, "preview_token", "", strip=False))
    out_opts["preview_advertise_host"] = validate_advertise_host(opt_str(out_opts, "preview_advertise_host", ""))
    if p_port > 0 and p_bind not in ("127.0.0.1", "::1", "localhost") and not p_token:
        raise ConfigError("non-loopback preview_bind requires preview_token")
    out_opts.update({"preview_port": p_port, "preview_bind": p_bind, "preview_token": p_token})


def validate_vb_config(cfg: Any) -> dict[str, Any]:
    """Fail-closed validation returning a normalized copy with materialized defaults."""
    if not isinstance(cfg, dict):
        raise ConfigError("vb config must be a JSON object")
    if unknown := sorted(set(cfg) - _TOP_KEYS):
        raise ConfigError(f"unknown top-level key(s): {unknown}")
    if cfg.get("schema") != VB_SCHEMA:
        raise ConfigError(f"schema must equal {VB_SCHEMA!r}")
    if missing := [k for k in ("device_id", "backend", "mqtt", "app") if k not in cfg]:
        raise ConfigError(f"missing required key(s): {missing}")
    if not is_valid_topic_segment(cfg["device_id"]):
        raise ConfigError("device_id must be a safe MQTT topic segment [A-Za-z0-9_.-]{1,64}")
    out = copy.deepcopy(cfg)
    backend = out["backend"]
    if not isinstance(backend, dict) or not isinstance(backend.get("name"), str) or not backend["name"].strip():
        raise ConfigError("backend.name must be a non-empty string")
    if not isinstance(backend.get("model_path"), str) or not backend["model_path"].strip():
        raise ConfigError("backend.model_path must be a non-empty string")
    sha = backend.get("model_sha256", "")
    if not isinstance(sha, str) or not _SHA256_RE.fullmatch(sha):
        raise ConfigError("backend.model_sha256 must be empty or 64 hex chars")
    backend["model_sha256"] = sha.lower()
    backend["score_threshold"] = check_num(backend.get("score_threshold", 0.35), "backend.score_threshold", 0.0, 1.0)
    backend["nms_threshold"] = check_num(backend.get("nms_threshold", 0.45), "backend.nms_threshold", 0.0, 1.0)
    tracker = out.setdefault("tracker", {})
    if not isinstance(tracker, dict) or sorted(set(tracker) - _TRACKER_KEYS):
        raise ConfigError("tracker invalid or contains unknown key(s)")
    if "anchor" in tracker and tracker["anchor"] not in ("center", "bottom_center"):
        raise ConfigError("tracker.anchor must be 'center' or 'bottom_center'")
    mqtt = out["mqtt"]
    if not isinstance(mqtt, dict):
        raise ConfigError("mqtt must be an object")
    mqtt["topic_root"] = validate_topic_root(mqtt.get("topic_root"))
    mqtt["port"] = check_int(mqtt.get("port", 1883), "mqtt.port", 1, 65535)
    mqtt["host"] = opt_str(mqtt, "host", "")
    mqtt["username"] = opt_str(mqtt, "username", "", strip=False)
    mqtt["password"] = opt_str(mqtt, "password", "", strip=False)
    for cred_key in ("username", "password"):
        if len(mqtt[cred_key].encode("utf-8")) > 65535:
            raise ConfigError(f"mqtt.{cred_key}: encoded UTF-8 length exceeds 65535 bytes")
    mqtt["keepalive_s"] = check_int(mqtt.get("keepalive_s", 30), "mqtt.keepalive_s", 1, 65535)
    mqtt["status_interval_s"] = check_num(mqtt.get("status_interval_s", 30.0), "mqtt.status_interval_s", 1.0, 3600.0)
    _validate_stream(out)
    _validate_app(out)
    return out


def build_vb_config(flat: Mapping[str, Any], *, model_path: str = "", input_size: int = 640) -> dict[str, Any]:
    """Build and validate normalized vb.config/1 from flat form inputs or vb_config_json."""
    if has_vb_config_override(flat):
        return validate_vb_config(parse_json_field(flat["vb_config_json"], "vb_config_json", dict))
    profile = opt_str(flat, "profile", "esk_hub_v1", allow_empty=False)
    if profile not in ALL_PROFILES:
        raise ConfigError(f"unknown profile {profile!r}")
    device_id = opt_str(flat, "device_id", "recamera-pro-01", allow_empty=False)
    stream_id = opt_str(flat, "stream_id", "cam-0", allow_empty=False)
    site_id = opt_str(flat, "site_id", "default-site", allow_empty=False)
    conf = check_num(flat.get("confidence", 0.35), "confidence", 0.0, 1.0)
    iou = check_num(flat.get("iou", 0.45), "iou", 0.0, 1.0)
    topic_root = opt_str(flat, "topic_root", "") or (
        f"vision/fire-smoke/{device_id}" if profile == "fire_smoke_v1"
        else f"sensecraft/security/{device_id}" if profile.startswith("esk_") or profile == "edge_security_v1"
        else f"{site_id}/parking/{stream_id}" if profile.startswith("parking_")
        else f"vision/{device_id}"
    )
    default_model = PROFILE_DEFAULT_MODEL.get(profile, "models/yolov8n_zoo_int8.rv1126b.rknn")
    flat_mp = opt_str(flat, "model_path", "")
    flat_sha = opt_str(flat, "model_sha256", "").lower()
    raw_trk = flat.get("tracker_enabled")
    if raw_trk is None:
        tracker_enabled = profile != "fire_smoke_v1"
    elif isinstance(raw_trk, bool):
        tracker_enabled = raw_trk
    else:
        raise ConfigError(f"tracker_enabled: must be a boolean, got {type(raw_trk).__name__}")
    return validate_vb_config({
        "schema": VB_SCHEMA, "device_id": device_id,
        "backend": {
            "name": "recamera_pro",
            "model_path": model_path or flat_mp or default_model,
            "model_sha256": flat_sha,
            "input_size": [int(input_size), int(input_size)], "align": "center",
            "score_threshold": conf, "nms_threshold": iou,
        },
        "tracker": {
            "enabled": tracker_enabled,
            "iou_threshold": check_num(flat.get("track_iou", 0.2), "track_iou", 0.0, 1.0),
            "max_lost_s": check_num(flat.get("track_max_lost", 0.75), "track_max_lost", 0.0),
            "min_hits": 1, "class_aware": True, "anchor": "center",
        },
        "analyzers": {"plugins": []},
        "mqtt": {
            "host": opt_str(flat, "mqtt_host", ""),
            "port": check_int(flat.get("mqtt_port", 1883), "mqtt.port", 1, 65535),
            "username": opt_str(flat, "mqtt_username", "", strip=False),
            "password": opt_str(flat, "mqtt_password", "", strip=False),
            "topic_root": topic_root,
            "status_interval_s": check_num(flat.get("status_interval", 30), "status_interval", 1.0, 3600.0),
        },
        "streams": [{"stream_id": stream_id, "url": "recamera://frame.sock",
            "options": {"max_fps": check_num(flat.get("max_fps", 0.0), "max_fps", 0.0, 120.0),
                        "classes_filter": parse_classes(flat.get("classes_filter", "")),
                        "analyzers": _build_analyzers(flat, profile, conf)}}],
        "app": {"name": "vision-generic", "module": "vision_generic.app:VisionGenericApp", "options": {
            "labels": parse_labels(flat.get("labels_json", ""), profile),
            "output": {
                "profile": profile, "publish_hz": check_num(flat.get("publish_hz", 1.0), "publish_hz", 0.1, 60.0),
                "preview_port": check_int(flat.get("preview_port", 0), "preview_port", 0, 65535),
                "preview_bind": opt_str(flat, "preview_bind", "127.0.0.1", allow_empty=False),
                "preview_token": opt_str(flat, "preview_token", "", strip=False),
                "preview_advertise_host": opt_str(flat, "preview_advertise_host", ""),
                "site_id": site_id,
                "capacity": check_int(flat.get("capacity", 50), "capacity", 0, 100000),
                "initial_occupancy": check_int(flat.get("initial_occupancy", 0), "initial_occupancy", 0, 200000),
                "entry_direction": opt_str(flat, "entry_direction", "forward", allow_empty=False),
                "unknown_after_s": check_num(flat.get("unknown_after_s", 10.0), "unknown_after_s", 0.5, 3600.0),
                "state_dir": opt_str(flat, "state_dir", ""),
            },
        }},
    })
