"""Shared fail-closed validation helpers for config_bridge and profiles."""
from __future__ import annotations

import hashlib
import ipaddress
import json
import math
import os
import re
from typing import Any, Mapping, Sequence

_TOPIC_SEG_RE = re.compile(r"^[A-Za-z0-9_.-]{1,64}$")
_EVENT_ID_RE = re.compile(r"^[A-Za-z0-9_.-]{1,200}$")
_PARKING_ID_RE = re.compile(r"^[a-z0-9-]{1,32}$")
_ASCII_UINT_RE = re.compile(r"^[0-9]+$")
VEHICLE_CLASS_MAP: dict[int, str] = {2: "car", 3: "motorcycle", 5: "bus", 7: "truck"}
VEHICLE_CLASS_IDS: tuple[int, ...] = tuple(VEHICLE_CLASS_MAP)
DEFAULT_LABELS = {
    "fire_smoke_v1": {"0": "smoke", "1": "fire"},
    "esk_hub_v1": {"0": "person"},
    "esk_device_v1": {"0": "person"},
    "edge_security_v1": {"0": "person"},
    "parking_counting_v1": {str(k): v for k, v in VEHICLE_CLASS_MAP.items()},
    "parking_slots_v1": {str(k): v for k, v in VEHICLE_CLASS_MAP.items()},
}
PROFILE_DEFAULT_MODEL: dict[str, str] = {
    "esk_hub_v1": "models/yolov8n_zoo_int8.rv1126b.rknn",
    "esk_device_v1": "models/yolov8n_zoo_int8.rv1126b.rknn",
    "edge_security_v1": "models/yolov8n_zoo_int8.rv1126b.rknn",
    "fire_smoke_v1": "models/fire_smoke_yolo11n.rv1126b.int8.rknn",
    "parking_counting_v1": "models/yolo8n_rawhead_int8.rknn",
    "parking_slots_v1": "models/yolo8n_rawhead_int8.rknn",
    "vb_default": "models/yolov8n_zoo_int8.rv1126b.rknn",
}
MODEL_CATALOG: dict[str, dict[str, Any]] = {
    "yolov8n_zoo_int8.rv1126b.rknn": {
        "classes": ["person"],
        "sha256": "bb14763094ff06e9f39246eb330da8ae42fb28d1302e2a9d819cf2af2420107a",
    },
    "fire_smoke_yolo11n.rv1126b.int8.rknn": {
        "classes": ["smoke", "fire"],
        "sha256": "64b1b194143e4cf4a424b9702eafe913e905ef82383fc1672424c049a036b294",
    },
    "yolo8n_rawhead_int8.rknn": {
        "classes": "coco80",
        "sha256": "5379721bb9b16fa3b9caceb8958175b2e8b0665d4ebcfe4e2524ad1db80d30da",
    },
}


class ConfigError(ValueError):
    """Raised when configuration translation or validation fails (fail-closed)."""


def is_valid_topic_segment(value: Any) -> bool:
    return isinstance(value, str) and bool(_TOPIC_SEG_RE.fullmatch(value)) and value not in (".", "..")


def is_valid_event_id(value: Any) -> bool:
    """Validate composite event IDs used in MQTT snapshot/<event_id> topics."""
    return isinstance(value, str) and bool(_EVENT_ID_RE.fullmatch(value)) and value not in (".", "..")


def validate_topic_root(value: Any) -> str:
    if not isinstance(value, str) or not value.strip() or "\x00" in value or "+" in value or "#" in value:
        raise ConfigError("mqtt.topic_root must be a valid non-empty MQTT publish prefix")
    root = value.strip().strip("/")
    if not root or any(not seg for seg in root.split("/")):
        raise ConfigError("mqtt.topic_root must not contain empty path segments")
    return root


_RESERVED_APPDATA_NAMES = frozenset(("config.json", "config.json.tmp", "manifest.json", "state.json"))


def has_vb_config_override(mapping: Mapping[str, Any]) -> bool:
    """Return True iff vb_config_json was explicitly supplied (rejecting non-str/dict types)."""
    if "vb_config_json" not in mapping or mapping["vb_config_json"] is None:
        return False
    val = mapping["vb_config_json"]
    if isinstance(val, str):
        return bool(val.strip())
    if isinstance(val, dict):
        return True
    raise ConfigError(f"vb_config_json: must be a JSON string or object, got {type(val).__name__}")


_DNS_HOST_RE = re.compile(r"^[A-Za-z0-9](?:[A-Za-z0-9-]{0,61}[A-Za-z0-9])?(?:\.[A-Za-z0-9](?:[A-Za-z0-9-]{0,61}[A-Za-z0-9])?)*$")


def validate_preview_token(token: str) -> str:
    if any(ord(ch) < 0x21 or ord(ch) > 0x7E or ch in ';",\\' for ch in token):
        raise ConfigError("preview_token must contain printable non-delimiter ASCII characters")
    return token


def validate_advertise_host(host: str) -> str:
    if not host:
        return ""
    if "%" in host or any(ch.isspace() for ch in host):
        raise ConfigError(f"preview_advertise_host must be a valid DNS hostname or IP address, got {host!r}")
    bracketed = host.startswith("[") and host.endswith("]")
    bare = host[1:-1] if bracketed else host
    try:
        addr = ipaddress.ip_address(bare)
        if bracketed and addr.version != 6:
            raise ConfigError(f"bracketed preview_advertise_host must be IPv6, got {host!r}")
        return host
    except ValueError:
        pass
    if len(host) <= 253 and _DNS_HOST_RE.fullmatch(host):
        return host
    raise ConfigError(f"preview_advertise_host must be a valid DNS hostname or IP address, got {host!r}")


def opt_str(
    mapping: Mapping[str, Any], key: str, default: str = "", *, allow_empty: bool = True, strip: bool = True
) -> str:
    """Validate optional string field strictly without coercing non-strings via str()."""
    val = mapping.get(key)
    if val is None:
        return default
    if not isinstance(val, str):
        raise ConfigError(f"{key}: must be a string, got {type(val).__name__}")
    out = val.strip() if strip else val
    if not (out.strip() if not strip else out):
        if key in mapping and not allow_empty:
            raise ConfigError(f"{key}: must be a non-empty string")
        return out if (not strip and val != "") else default
    return out


def check_num(val: Any, name: str, lo: float, hi: float | None = None) -> float:
    if isinstance(val, bool) or not isinstance(val, (int, float)):
        raise ConfigError(f"{name}: must be a finite number")
    try:
        fv = float(val)
    except (OverflowError, TypeError, ValueError) as exc:
        raise ConfigError(f"{name}: invalid float ({exc})") from exc
    if not math.isfinite(fv) or fv < lo or (hi is not None and fv > hi):
        raise ConfigError(f"{name}: out of range ({val!r})")
    return fv


def check_int(val: Any, name: str, lo: int, hi: int | None = None) -> int:
    if isinstance(val, bool) or not isinstance(val, int) or val < lo or (hi is not None and val > hi):
        raise ConfigError(f"{name}: must be an integer in [{lo}, {hi}], got {val!r}")
    return val


def parse_json_field(raw: Any, name: str, expected: type) -> Any:
    if raw is None or (isinstance(raw, str) and not raw.strip()):
        return expected()
    if isinstance(raw, str):
        try:
            raw = json.loads(raw)
        except json.JSONDecodeError as exc:
            raise ConfigError(f"{name}: invalid JSON ({exc})") from exc
    if not isinstance(raw, expected):
        raise ConfigError(f"{name}: expected {expected.__name__}")
    return raw


def parse_labels(raw: Any, profile: str) -> dict[str, str]:
    obj = parse_json_field(raw, "labels_json", dict)
    if not obj:
        return dict(DEFAULT_LABELS.get(profile, {}))
    out: dict[str, str] = {}
    for k, v in obj.items():
        ks = str(k)
        if not _ASCII_UINT_RE.fullmatch(ks) or not isinstance(v, str) or not v.strip():
            raise ConfigError(f"labels_json: invalid entry {k!r}: {v!r}")
        out[ks] = v.strip()
    return out


def parse_classes(raw: Any) -> list[int]:
    if raw is None or (isinstance(raw, str) and not raw.strip()):
        return []
    items = [p.strip() for p in raw.split(",") if p.strip()] if isinstance(raw, str) else raw
    if not isinstance(items, list):
        raise ConfigError("classes_filter: expected comma-separated ints or list")
    out: list[int] = []
    for item in items:
        if isinstance(item, bool) or isinstance(item, float):
            raise ConfigError(f"classes_filter: invalid class id {item!r}")
        if isinstance(item, str):
            if not _ASCII_UINT_RE.fullmatch(item):
                raise ConfigError(f"classes_filter: invalid class id {item!r}")
            cid = int(item)
        elif isinstance(item, int):
            cid = item
        else:
            raise ConfigError(f"classes_filter: invalid class id {item!r}")
        if cid < 0:
            raise ConfigError(f"classes_filter: class id must be >= 0, got {cid}")
        out.append(cid)
    return out


def resolve_safe_model_path(
    raw_path: str, *, profile: str, app_dir: str, extra_roots: Sequence[str] = ()
) -> str:
    """Resolve model path fail-closed within app_dir or declared artifact roots."""
    if not isinstance(raw_path, str):
        raise ConfigError("model_path must be a string")
    rel = raw_path.strip() or PROFILE_DEFAULT_MODEL.get(profile, "")
    if not rel or "\x00" in rel:
        raise ConfigError(f"invalid model_path {raw_path!r} for profile {profile!r}")
    if ".." in rel.replace("\\", "/").split("/") or "\\" in rel:
        raise ConfigError(f"model_path traversal rejected: {raw_path!r}")
    if not rel.lower().endswith(".rknn"):
        raise ConfigError(f"model_path must point to an .rknn file: {raw_path!r}")
    roots = [os.path.realpath(app_dir)]
    for root in extra_roots:
        if root and os.path.isdir(root):
            roots.append(os.path.realpath(root))
    candidates = [rel] if os.path.isabs(rel) else [os.path.join(r, rel) for r in roots]
    for candidate in candidates:
        real_target = os.path.realpath(candidate)
        contained = False
        for root in roots:
            try:
                if os.path.commonpath([root, real_target]) == root:
                    contained = True
                    break
            except ValueError:
                continue
        if not contained:
            raise ConfigError(f"model_path escapes allowed roots: {raw_path!r}")
        if os.path.isfile(real_target):
            return real_target
    raise ConfigError(f"selected model file missing: {rel!r}")


def resolve_safe_state_dir(
    raw_dir: str, *, app_id: str, site_id: str, stream_id: str, appdata_dir: str | None = None
) -> str:
    """Resolve parking persistence dir strictly inside <appdata_root>/<app_id>."""
    if not _PARKING_ID_RE.fullmatch(site_id) or not _PARKING_ID_RE.fullmatch(stream_id):
        raise ConfigError(f"invalid parking identity for state_dir: site={site_id!r}, stream={stream_id!r}")
    if not isinstance(raw_dir, str) or "\x00" in raw_dir or "\\" in raw_dir:
        raise ConfigError(f"invalid state_dir: {raw_dir!r}")
    from kit import config as _cfg
    base = os.path.join(appdata_dir if appdata_dir is not None else _cfg.appdata_root(), app_id)
    real_base = os.path.realpath(base)
    cleaned = raw_dir.strip()
    if cleaned and ".." in cleaned.split("/"):
        raise ConfigError(f"state_dir traversal rejected: {raw_dir!r}")
    if not cleaned:
        target = os.path.join(real_base, "parking-state", site_id, stream_id)
    else:
        rel_parts = [p for p in cleaned.split("/") if p and p != "."]
        if rel_parts and rel_parts[0] in _RESERVED_APPDATA_NAMES:
            raise ConfigError(f"state_dir collides with reserved appdata path: {raw_dir!r}")
        root_cand = cleaned if os.path.isabs(cleaned) else os.path.join(real_base, cleaned)
        real_cand = os.path.realpath(root_cand)
        try:
            if os.path.commonpath([real_base, real_cand]) != real_base:
                raise ConfigError(f"state_dir escapes appdata root: {raw_dir!r}")
        except ValueError as exc:
            raise ConfigError(f"state_dir escapes appdata root: {raw_dir!r}") from exc
        rel_to_base = os.path.relpath(real_cand, real_base)
        if rel_to_base.split(os.sep, 1)[0] in _RESERVED_APPDATA_NAMES:
            raise ConfigError(f"state_dir collides with reserved appdata path: {raw_dir!r}")
        target = os.path.join(real_cand, site_id, stream_id)
    real_target = os.path.realpath(target)
    try:
        if os.path.commonpath([real_base, real_target]) != real_base or real_target == real_base:
            raise ConfigError(f"state_dir escapes appdata root: {raw_dir!r}")
    except ValueError as exc:
        raise ConfigError(f"state_dir escapes appdata root: {raw_dir!r}") from exc
    return real_target


def resolve_catalog_model_classes(
    model_path: str,
    *,
    logical_name: str = "",
    labels_override: Mapping[str, str] | None = None,
    app_dir: str | None = None,
) -> tuple[list[str], str]:
    """Return (classes, catalog_sha256) for a selected model file."""
    from kit.app import resolve_class_names

    name = os.path.basename(logical_name) if logical_name else os.path.basename(model_path)
    entry = MODEL_CATALOG.get(name) or MODEL_CATALOG.get(os.path.basename(model_path))
    if entry is not None:
        resolved = resolve_class_names(entry["classes"], app_dir=app_dir, who="vision-generic")
        if resolved is None:
            raise ConfigError(f"could not resolve catalog classes for {name!r}")
        return list(resolved), str(entry.get("sha256", "")).lower()
    if isinstance(labels_override, Mapping) and len(labels_override) > 0:
        validated: dict[int, str] = {}
        for k, v in labels_override.items():
            ks = str(k)
            if not _ASCII_UINT_RE.fullmatch(ks) or not isinstance(v, str) or not v.strip():
                raise ConfigError(f"labels_json: invalid entry {k!r}: {v!r}")
            idx = int(ks)
            if idx > 1024:
                raise ConfigError("labels_json class index exceeds 1024")
            validated[idx] = v.strip()
        classes = [""] * (max(validated) + 1)
        for idx, lbl in validated.items():
            classes[idx] = lbl
        return classes, ""
    raise ConfigError(f"unknown model {name!r}; declare non-empty labels_json or use a catalog model")


def _check_parking_classes(cls_list: Any, label: str) -> None:
    if not isinstance(cls_list, list) or not cls_list or not set(cls_list).issubset(VEHICLE_CLASS_MAP):
        raise ConfigError(f"{label} must be a non-empty subset of {list(VEHICLE_CLASS_IDS)}, got {cls_list!r}")


def verify_profile_model_compatibility(
    vb_config: Mapping[str, Any], model_classes: Sequence[str], loaded_model_path: str = ""
) -> None:
    """Fail closed if profile label/analyzer semantics disagree with the loaded model."""
    cfg_model = str(vb_config.get("backend", {}).get("model_path", ""))
    if loaded_model_path and cfg_model and os.path.basename(cfg_model) != os.path.basename(loaded_model_path):
        raise ConfigError(f"configured model {cfg_model!r} does not match loaded model {loaded_model_path!r}")
    profile = vb_config["app"]["options"]["output"]["profile"]
    labels = vb_config["app"]["options"].get("labels") or {}
    if profile == "fire_smoke_v1":
        if not model_classes or not {"fire", "smoke"}.issubset({str(c).lower() for c in model_classes}):
            raise ConfigError(f"fire_smoke_v1 requires a fire/smoke model, got classes={list(model_classes)!r}")
        required = {str(i): str(c).lower() for i, c in enumerate(model_classes) if str(c).lower() in ("fire", "smoke")}
        for cid, expected in required.items():
            if str(labels.get(cid, "")).lower() != expected:
                raise ConfigError(f"fire_smoke_v1 requires labels[{cid!r}]={expected!r}, got {labels.get(cid)!r}")
        for cid, lbl in labels.items():
            idx = int(cid)
            if idx >= len(model_classes) or str(model_classes[idx]).lower() != str(lbl).lower():
                raise ConfigError(f"fire_smoke_v1 label {cid}:{lbl!r} disagrees with model classes={list(model_classes)!r}")
        req_ids = {int(k) for k in required}
        for an in vb_config["streams"][0]["options"]["analyzers"]:
            if an["name"] != "temporal_debounce":
                continue
            an_classes = an["config"].get("classes")
            if not isinstance(an_classes, list) or not an_classes or not set(an_classes).issubset(req_ids):
                raise ConfigError(f"fire_smoke_v1 temporal_debounce.classes={an_classes!r} must be a non-empty subset of {sorted(req_ids)}")
    elif profile in ("esk_hub_v1", "esk_device_v1", "edge_security_v1") and model_classes and str(model_classes[0]).lower() != "person":
        raise ConfigError(f"{profile} expects class 0='person', got classes={list(model_classes)!r}")
    elif profile in ("parking_counting_v1", "parking_slots_v1"):
        for cid, expected in VEHICLE_CLASS_MAP.items():
            if cid >= len(model_classes) or str(model_classes[cid]).lower() != expected:
                raise ConfigError(f"{profile} requires COCO vehicle class {cid}={expected!r}, got classes={list(model_classes)[:10]!r}")
        out_opts = vb_config["app"]["options"]["output"]
        site_id = str(out_opts.get("site_id", "default-site"))
        stream_id = str(vb_config["streams"][0]["stream_id"])
        if not _PARKING_ID_RE.fullmatch(site_id) or not _PARKING_ID_RE.fullmatch(stream_id):
            raise ConfigError(f"{profile} requires site_id and stream_id matching [a-z0-9-]{{1,32}}, got site={site_id!r}, stream={stream_id!r}")
        an_name = "line_cross" if profile == "parking_counting_v1" else "slot_coverage"
        matches = [a for a in vb_config["streams"][0]["options"]["analyzers"] if a["name"] == an_name]
        if len(matches) != 1:
            raise ConfigError(f"{profile} requires exactly one {an_name} analyzer, got {len(matches)}")
        an_cfg = matches[0]["config"]
        _check_parking_classes(an_cfg.get("classes"), f"{profile} {an_name}.classes")
        cf = vb_config["streams"][0]["options"].get("classes_filter") or []
        if profile == "parking_counting_v1":
            if cf and not set(cf).intersection(an_cfg["classes"]):
                raise ConfigError(f"{profile} {an_name}.classes={an_cfg['classes']!r} is disjoint from classes_filter={cf!r}")
        elif profile == "parking_slots_v1":
            for si, slot in enumerate(an_cfg.get("slots") or ()):
                if isinstance(slot, dict):
                    has_slot_cls = slot.get("classes") is not None
                    if has_slot_cls:
                        _check_parking_classes(slot["classes"], f"{profile} slot_coverage.slots[{si}].classes")
                    eff_cls = slot["classes"] if has_slot_cls else an_cfg["classes"]
                    if cf and not set(cf).intersection(eff_cls):
                        raise ConfigError(
                            f"{profile} slot_coverage.slots[{si}].classes={eff_cls!r} is disjoint from classes_filter={cf!r}"
                        )
    if profile == "esk_device_v1":
        allowed_lc = {
            "lines", "band", "segment_margin", "min_travel",
            "reborn_window_s", "reborn_dist", "min_track_frames", "classes", "line_chain_gap_ms",
        }
        for an in vb_config["streams"][0]["options"]["analyzers"]:
            if an["name"] != "line_cross":
                continue
            cfg = an["config"]
            if unknown := sorted(set(cfg) - allowed_lc):
                raise ConfigError(f"esk_device_v1 line_cross contains unsupported key(s): {unknown}")
            if "segment_margin" in cfg and float(check_num(cfg["segment_margin"], "line_cross.segment_margin", 0.0, 1.0)) != 0.0:
                raise ConfigError("esk_device_v1 line_cross requires segment_margin=0.0 (exact finite segment)")
            if "line_chain_gap_ms" in cfg:
                check_num(cfg["line_chain_gap_ms"], "line_cross.line_chain_gap_ms", 0.0)
            lines = cfg.get("lines")
            if isinstance(lines, list):
                for li, ln in enumerate(lines):
                    if not isinstance(ln, dict) or (extra := sorted(set(ln) - {"id", "a", "b"})):
                        raise ConfigError(f"esk_device_v1 line_cross.lines[{li}] contains unsupported key(s): {extra if isinstance(ln, dict) else type(ln).__name__}")
    classes_filter = vb_config["streams"][0]["options"].get("classes_filter") or []
    if classes_filter:
        cf_set = set(classes_filter)
        for an in vb_config["streams"][0]["options"]["analyzers"]:
            if an["name"] == "temporal_debounce":
                an_classes = an["config"].get("classes")
                if isinstance(an_classes, list) and an_classes and not cf_set.intersection(an_classes):
                    raise ConfigError(
                        f"temporal_debounce.classes={an_classes!r} is disjoint from classes_filter={classes_filter!r}"
                    )


def verify_model_sha256(path: str, expected: str) -> str:
    """Compute SHA-256 of model file and fail closed if expected is non-empty and differs."""
    if not path or not os.path.isfile(path):
        raise ConfigError(f"model file missing: {path!r}")
    digest = hashlib.sha256()
    with open(path, "rb") as fh:
        for chunk in iter(lambda: fh.read(1 << 20), b""):
            digest.update(chunk)
    actual = digest.hexdigest()
    if (exp := (expected or "").strip().lower()) and actual != exp:
        raise ConfigError(f"model_sha256 mismatch for {path}: expected {exp}, got {actual}")
    return actual
