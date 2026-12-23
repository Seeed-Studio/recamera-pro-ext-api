"""Shared fail-closed validation helpers for config_bridge and profiles."""
from __future__ import annotations

import hashlib
import json
import math
import os
import re
from typing import Any, Mapping, Sequence

_TOPIC_SEG_RE = re.compile(r"^[A-Za-z0-9_.-]{1,64}$")
_EVENT_ID_RE = re.compile(r"^[A-Za-z0-9_.-]{1,200}$")
_ASCII_UINT_RE = re.compile(r"^[0-9]+$")
DEFAULT_LABELS = {
    "fire_smoke_v1": {"0": "smoke", "1": "fire"},
    "esk_hub_v1": {"0": "person"},
    "esk_device_v1": {"0": "person"},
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
    elif profile in ("esk_hub_v1", "esk_device_v1") and model_classes and str(model_classes[0]).lower() != "person":
        raise ConfigError(f"{profile} expects class 0='person', got classes={list(model_classes)!r}")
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
