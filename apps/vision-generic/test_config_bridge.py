"""Unit tests for config_bridge (normalization, fail-closed validation, model parity)."""
from __future__ import annotations

import hashlib
import json
import sys
from pathlib import Path

import pytest

APP_DIR = Path(__file__).resolve().parent
if str(APP_DIR) not in sys.path:
    sys.path.insert(0, str(APP_DIR))

from config_bridge import (
    MODEL_CATALOG,
    PROFILE_DEFAULT_MODEL,
    ConfigError,
    build_vb_config,
    is_valid_topic_segment,
    resolve_catalog_model_classes,
    resolve_safe_model_path,
    resolve_safe_state_dir,
    validate_vb_config,
    verify_model_sha256,
    verify_profile_model_compatibility,
)


def test_esk_hub_default_translation_secure_preview():
    cfg = build_vb_config({"profile": "esk_hub_v1", "device_id": "cam-a", "stream_id": "s0"})
    assert cfg["schema"] == "vb.config/1"
    assert cfg["tracker"]["enabled"] is True
    assert cfg["mqtt"]["topic_root"] == "sensecraft/security/cam-a"
    assert cfg["app"]["options"]["labels"] == {"0": "person"}
    out = cfg["app"]["options"]["output"]
    assert out["profile"] == "esk_hub_v1" and out["preview_port"] == 0 and out["preview_bind"] == "127.0.0.1"


def test_fire_smoke_default_translation_and_model_check():
    cfg = build_vb_config({
        "profile": "fire_smoke_v1", "device_id": "yard-1",
        "window_size": 8, "min_hits": 5, "cooldown_s": 5.0, "confidence": 0.4,
    })
    assert cfg["tracker"]["enabled"] is False
    assert cfg["mqtt"]["topic_root"] == "vision/fire-smoke/yard-1"
    assert cfg["app"]["options"]["labels"] == {"0": "smoke", "1": "fire"}
    with pytest.raises(ConfigError, match="fire/smoke model"):
        verify_profile_model_compatibility(cfg, ["person"], cfg["backend"]["model_path"])
    with pytest.raises(ConfigError, match="fire/smoke model"):
        verify_profile_model_compatibility(cfg, [], cfg["backend"]["model_path"])
    verify_profile_model_compatibility(cfg, ["smoke", "fire"], cfg["backend"]["model_path"])
    # N6: Incomplete/omitted labels fail closed for fire_smoke_v1.
    cfg_partial = build_vb_config({"profile": "fire_smoke_v1", "labels_json": '{"0": "smoke"}'})
    with pytest.raises(ConfigError, match="requires labels"):
        verify_profile_model_compatibility(cfg_partial, ["smoke", "fire"], cfg_partial["backend"]["model_path"])
    # R3 Major 5: mixed-case labels normalize canonically to lowercase.
    cfg_case = build_vb_config({"profile": "fire_smoke_v1", "labels_json": '{"0": "SMOKE", "1": "Fire"}'})
    assert cfg_case["app"]["options"]["labels"] == {"0": "smoke", "1": "fire"}
    verify_profile_model_compatibility(cfg_case, ["smoke", "fire"], cfg_case["backend"]["model_path"])
    # R3 Major 4: non-[0,1] layout automatically derives [1,2], and rejects explicit [0,1] ("person") in debounce.
    cfg_3cls = build_vb_config({"profile": "fire_smoke_v1", "labels_json": '{"0": "person", "1": "smoke", "2": "fire"}'})
    assert cfg_3cls["streams"][0]["options"]["analyzers"][0]["config"]["classes"] == [1, 2]
    verify_profile_model_compatibility(cfg_3cls, ["person", "smoke", "fire"], cfg_3cls["backend"]["model_path"])
    cfg_3cls_bad = build_vb_config({
        "profile": "fire_smoke_v1", "labels_json": '{"0": "person", "1": "smoke", "2": "fire"}',
        "analyzers_json": '[{"name":"temporal_debounce","config":{"window_size":8,"min_hits":5,"cooldown_s":5.0,"classes":[0,1]}}]',
    })
    with pytest.raises(ConfigError, match="temporal_debounce.classes"):
        verify_profile_model_compatibility(cfg_3cls_bad, ["person", "smoke", "fire"], cfg_3cls_bad["backend"]["model_path"])
    with pytest.raises(ConfigError, match="does not match loaded model"):
        verify_profile_model_compatibility(cfg, ["smoke", "fire"], "/other/person.rknn")


def test_vb_config_override_materializes_defaults_and_normalizes_classes():
    raw = {
        "schema": "vb.config/1", "device_id": "d1",
        "backend": {"name": "recamera_pro", "model_path": "m.rknn"},
        "mqtt": {"host": "", "port": 1883, "topic_root": "custom/root"},
        "streams": [{"stream_id": "main", "url": "recamera://frame.sock",
                     "options": {"classes_filter": "0,1", "analyzers": []}}],
        "app": {"module": "x:Y", "options": {"output": {"profile": "vb_default"}}},
    }
    cfg = build_vb_config({"vb_config_json": json.dumps(raw)})
    assert cfg["backend"]["score_threshold"] == 0.35 and cfg["backend"]["nms_threshold"] == 0.45
    assert cfg["streams"][0]["options"]["classes_filter"] == [0, 1]
    assert cfg["app"]["options"]["output"]["preview_port"] == 0


@pytest.mark.parametrize("bad", [
    {"profile": "unknown_profile"},
    {"labels_json": "{bad json"},
    {"labels_json": '{"abc": "fire"}'},
    {"labels_json": '{"²": "fire"}'},
    {"analyzers_json": '{"not": "list"}'},
    {"confidence": 1.5},
    {"confidence": float("nan")},
    {"confidence": 10**400},
    {"window_size": 4, "min_hits": 5, "profile": "fire_smoke_v1"},
    {"mqtt_port": 70000},
    {"model_sha256": "deadbeef"},
    {"classes_filter": "0,-1"},
    {"classes_filter": "²"},
    {"classes_filter": [1.5]},
    {"device_id": "bad/id+#"},
    {"topic_root": "a/+/b"},
    {"topic_root": "a//b"},
    {"profile": "esk_hub_v1", "tracker_enabled": False},  # N4
    {"profile": "fire_smoke_v1", "analyzers_json": '[{"name":"count_threshold","config":{"max_count":1,"hold_s":1.0}}]'},  # N5
    {"preview_port": 8099, "preview_bind": "0.0.0.0", "preview_token": ""},
    {"vb_config_json": '{"schema": "vb.config/99"}'},
    {"vb_config_json": '{"schema": "vb.config/1", "device_id": "d", "backend": {"name": "r", "model_path": "m"}, "mqtt": {"topic_root": "t"}, "streams": [1], "app": {"module": "a"}}'},
    {"vb_config_json": '{"schema": "vb.config/1", "device_id": "d", "backend": {"name": "r", "model_path": "m"}, "mqtt": {"topic_root": "t"}, "streams": [{"stream_id": "s", "options": {"analyzers": []}}], "app": {"module": "a", "options": {"output": {"profile": "fire_smoke_v1"}}}}'},  # N5
    {"vb_config_json": '{"schema": "vb.config/1", "device_id": "d", "backend": {"name": "r", "model_path": "m"}, "tracker": {"bogus": 1}, "mqtt": {"topic_root": "t"}, "streams": [{"stream_id": "s"}], "app": {"module": "a"}}'},
])
def test_fail_closed_invalid_configs(bad):
    with pytest.raises(ConfigError):
        build_vb_config(bad)


def test_topic_segment_validation():
    assert is_valid_topic_segment("evt-123_ok.1") is True
    for bad in ("", ".", "..", "a/b", "a+b", "a#b", "a b", "x" * 65):
        assert is_valid_topic_segment(bad) is False


def test_verify_model_sha256(tmp_path):
    p = tmp_path / "m.rknn"
    p.write_bytes(b"hello-rknn")
    digest = hashlib.sha256(b"hello-rknn").hexdigest()
    assert verify_model_sha256(str(p), digest) == digest
    assert verify_model_sha256(str(p), "") == digest
    with pytest.raises(ConfigError, match="mismatch"):
        verify_model_sha256(str(p), "0" * 64)
    with pytest.raises(ConfigError, match="missing"):
        verify_model_sha256(str(tmp_path / "nope.rknn"), "")


def test_validate_rejects_bad_analyzer_entry():
    cfg = build_vb_config({"profile": "vb_default"})
    cfg["streams"][0]["options"]["analyzers"] = [{"name": "zone"}]
    with pytest.raises(ConfigError):
        validate_vb_config(cfg)


def test_edge_security_and_parking_config_and_compatibility():
    es = build_vb_config({"profile": "edge_security_v1", "device_id": "sec-a", "stream_id": "s0"})
    assert es["tracker"]["enabled"] is True
    assert es["mqtt"]["topic_root"] == "sensecraft/security/sec-a"
    verify_profile_model_compatibility(es, ["person"], es["backend"]["model_path"])
    with pytest.raises(ConfigError, match="person"):
        verify_profile_model_compatibility(es, ["smoke", "fire"], es["backend"]["model_path"])

    lc_an = json.dumps([{"name": "line_cross", "config": {
        "lines": [{"id": "gate", "a": [0.0, 0.5], "b": [1.0, 0.5]}],
    }}])
    pc = build_vb_config({
        "profile": "parking_counting_v1", "site_id": "lot-a", "stream_id": "gate-1",
        "capacity": 40, "initial_occupancy": 5, "entry_direction": "backward",
        "analyzers_json": lc_an,
    })
    assert pc["mqtt"]["topic_root"] == "lot-a/parking/gate-1"
    assert pc["streams"][0]["options"]["analyzers"][0]["config"]["classes"] == [2, 3, 5, 7]
    coco_cls, coco_sha = resolve_catalog_model_classes("models/yolo8n_rawhead_int8.rknn")
    assert len(coco_cls) == 80 and coco_sha == MODEL_CATALOG["yolo8n_rawhead_int8.rknn"]["sha256"]
    verify_profile_model_compatibility(pc, coco_cls, pc["backend"]["model_path"])
    with pytest.raises(ConfigError, match="COCO vehicle"):
        verify_profile_model_compatibility(pc, ["person"], pc["backend"]["model_path"])
    with pytest.raises(ConfigError, match="COCO vehicle"):
        verify_profile_model_compatibility(pc, ["smoke", "fire"], pc["backend"]["model_path"])

    slot_an = json.dumps([{"name": "slot_coverage", "config": {
        "slots": [{"id": "s1", "polygon": [[0.1, 0.1], [0.4, 0.1], [0.4, 0.5], [0.1, 0.5]]}],
    }}])
    ps = build_vb_config({
        "profile": "parking_slots_v1", "site_id": "lot-a", "stream_id": "bay-1",
        "analyzers_json": slot_an,
    })
    assert ps["tracker"]["enabled"] is True  # m2: matches manifest.json default
    assert PROFILE_DEFAULT_MODEL["vb_default"] == "models/yolov8n_zoo_int8.rv1126b.rknn"  # M11
    # Verify effective manifest defaults match bridge behavior for parking_slots_v1.
    from kit import config as kit_cfg
    man = json.loads((APP_DIR / "manifest.json").read_text(encoding="utf-8"))
    flat_man = kit_cfg.flatten_schema(man)
    flat_man.update({"profile": "parking_slots_v1", "analyzers_json": slot_an})
    assert build_vb_config(flat_man)["tracker"]["enabled"] is True
    assert ps["streams"][0]["options"]["analyzers"][0]["config"]["classes"] == [2, 3, 5, 7]
    verify_profile_model_compatibility(ps, coco_cls, ps["backend"]["model_path"])
    # M8: per-slot vehicle filter disjoint from global classes_filter must fail closed.
    disjoint_slot_an = json.dumps([{"name": "slot_coverage", "config": {
        "slots": [{"id": "s1", "polygon": [[0.1, 0.1], [0.4, 0.1], [0.4, 0.5], [0.1, 0.5]], "classes": [7]}],
    }}])
    ps_disjoint = build_vb_config({
        "profile": "parking_slots_v1", "site_id": "lot-a", "stream_id": "bay-1",
        "classes_filter": "2", "analyzers_json": disjoint_slot_an,
    })
    with pytest.raises(ConfigError, match="slots\\[0\\]\\.classes.*disjoint"):
        verify_profile_model_compatibility(ps_disjoint, coco_cls, ps_disjoint["backend"]["model_path"])
    # R2-M4: valid per-slot override [7] with global classes_filter="7" and analyzer default [2] MUST pass.
    valid_override_an = json.dumps([{"name": "slot_coverage", "config": {
        "classes": [2],
        "slots": [{"id": "s1", "polygon": [[0.1, 0.1], [0.4, 0.1], [0.4, 0.5], [0.1, 0.5]], "classes": [7]}],
    }}])
    ps_override = build_vb_config({
        "profile": "parking_slots_v1", "site_id": "lot-a", "stream_id": "bay-1",
        "classes_filter": "7", "analyzers_json": valid_override_an,
    })
    verify_profile_model_compatibility(ps_override, coco_cls, ps_override["backend"]["model_path"])
    # R2-M1: malformed types and explicit empty required strings must NOT coerce to defaults.
    for bad_identity in (
        {"profile": "parking_counting_v1", "site_id": False, "analyzers_json": lc_an},
        {"profile": "parking_counting_v1", "site_id": "", "analyzers_json": lc_an},
        {"profile": "parking_counting_v1", "stream_id": 12, "analyzers_json": lc_an},
        {"profile": "parking_counting_v1", "state_dir": 123, "analyzers_json": lc_an},
        {"profile": "edge_security_v1", "model_path": []},
        {"profile": "edge_security_v1", "model_sha256": False},
    ):
        with pytest.raises(ConfigError):
            build_vb_config(bad_identity)
    # R2-M2: invalid output.capacity is rejected even for non-parking profiles.
    bad_cap_ov = {
        "schema": "vb.config/1", "device_id": "d1",
        "backend": {"name": "recamera_pro", "model_path": "models/yolov8n_zoo_int8.rv1126b.rknn"},
        "mqtt": {"host": "", "port": 1883, "topic_root": "sensecraft/security/d1"},
        "streams": [{"stream_id": "cam-0", "url": "recamera://frame.sock", "options": {"analyzers": []}}],
        "app": {"module": "x:Y", "options": {"labels": {"0": "person"}, "output": {"profile": "edge_security_v1", "capacity": "bad"}}},
    }
    with pytest.raises(ConfigError, match="capacity"):
        build_vb_config({"vb_config_json": json.dumps(bad_cap_ov)})
    # R3-M3: preview_token syntax and mqtt.keepalive_s checked in shared config validation.
    with pytest.raises(ConfigError, match="preview_token"):
        build_vb_config({"preview_port": 8123, "preview_token": "bad;token"})
    bad_ka_ov = json.loads(json.dumps(bad_cap_ov))
    bad_ka_ov["app"]["options"]["output"]["capacity"] = 10
    bad_ka_ov["mqtt"]["keepalive_s"] = "bad"
    with pytest.raises(ConfigError, match="keepalive_s"):
        build_vb_config({"vb_config_json": json.dumps(bad_ka_ov)})
    # R3-M4: false-valued vb_config_json and non-bool tracker_enabled fail closed.
    for bad_ov in (False, 0, [], {}):
        with pytest.raises(ConfigError):
            build_vb_config({"vb_config_json": bad_ov})
    with pytest.raises(ConfigError, match="tracker_enabled"):
        build_vb_config({"tracker_enabled": "false"})
    # R3-M7: MQTT credentials preserve leading/trailing whitespace verbatim.
    cred_cfg = build_vb_config({"mqtt_username": " user ", "mqtt_password": " abc "})
    assert cred_cfg["mqtt"]["username"] == " user " and cred_cfg["mqtt"]["password"] == " abc "
    # R4-m1 + R4-m2 + R5-m2: advertised preview host syntax (no bracketed IPv4/scope) and MQTT UTF-8 length cap.
    for bad_host in ("camera host", "[127.0.0.1]", "fe80::1%bad host"):
        with pytest.raises(ConfigError, match="preview_advertise_host"):
            build_vb_config({"preview_port": 8123, "preview_advertise_host": bad_host})
    assert build_vb_config({"preview_port": 8123, "preview_advertise_host": "::1"})["app"]["options"]["output"]["preview_advertise_host"] == "::1"
    assert build_vb_config({"preview_port": 8123, "preview_advertise_host": "[::1]"})["app"]["options"]["output"]["preview_advertise_host"] == "[::1]"
    with pytest.raises(ConfigError, match="65535"):
        build_vb_config({"mqtt_username": "u", "mqtt_password": "a" * 65536})

    # Fail-closed parking validations.
    for bad_cfg in (
        {"profile": "parking_counting_v1"},
        {"profile": "parking_slots_v1"},
        {"profile": "parking_counting_v1", "tracker_enabled": False, "analyzers_json": lc_an},
        {"profile": "parking_counting_v1", "entry_direction": "left", "analyzers_json": lc_an},
        {"profile": "parking_counting_v1", "unknown_after_s": 0.1, "analyzers_json": lc_an},
    ):
        with pytest.raises(ConfigError):
            build_vb_config(bad_cfg)
    bad_site = build_vb_config({"profile": "parking_counting_v1", "site_id": "BAD_SITE", "analyzers_json": lc_an})
    with pytest.raises(ConfigError, match="site_id"):
        verify_profile_model_compatibility(bad_site, coco_cls, bad_site["backend"]["model_path"])
    bad_cls_an = json.dumps([{"name": "line_cross", "config": {
        "lines": [{"id": "gate", "a": [0.0, 0.5], "b": [1.0, 0.5]}], "classes": [0],
    }}])
    bad_cls = build_vb_config({"profile": "parking_counting_v1", "analyzers_json": bad_cls_an})
    with pytest.raises(ConfigError, match="subset"):
        verify_profile_model_compatibility(bad_cls, coco_cls, bad_cls["backend"]["model_path"])
    bad_slot_an = json.dumps([{"name": "slot_coverage", "config": {
        "slots": [{"id": "s1", "polygon": [[0.1, 0.1], [0.4, 0.1], [0.4, 0.5], [0.1, 0.5]], "classes": [0]}],
    }}])
    bad_slot_cls = build_vb_config({"profile": "parking_slots_v1", "analyzers_json": bad_slot_an})
    with pytest.raises(ConfigError, match="slots\\[0\\]\\.classes"):
        verify_profile_model_compatibility(bad_slot_cls, coco_cls, bad_slot_cls["backend"]["model_path"])


def test_resolve_safe_model_path_and_catalog_lookup(tmp_path):
    app_dir = tmp_path / "app"
    models_root = tmp_path / "shared_models"
    (app_dir / "models").mkdir(parents=True)
    models_root.mkdir()
    person = app_dir / "models" / "yolov8n_zoo_int8.rv1126b.rknn"
    person.write_bytes(b"p")
    outside = tmp_path / "evil.rknn"
    outside.write_bytes(b"e")
    escape_link = app_dir / "models" / "escape.rknn"
    escape_link.symlink_to(outside)
    blob = models_root / "64b1b194deadbeef"
    blob.write_bytes(b"fs")
    good_link = app_dir / "models" / "fire_smoke_yolo11n.rv1126b.int8.rknn"
    good_link.symlink_to(blob)

    assert resolve_safe_model_path("", profile="edge_security_v1", app_dir=str(app_dir)) == str(person.resolve())
    resolved_fs = resolve_safe_model_path(
        "models/fire_smoke_yolo11n.rv1126b.int8.rknn",
        profile="fire_smoke_v1", app_dir=str(app_dir), extra_roots=[str(models_root)],
    )
    assert resolved_fs == str(blob.resolve())
    fs_cls, fs_sha = resolve_catalog_model_classes(resolved_fs, logical_name="fire_smoke_yolo11n.rv1126b.int8.rknn")
    assert fs_cls == ["smoke", "fire"] and fs_sha == MODEL_CATALOG["fire_smoke_yolo11n.rv1126b.int8.rknn"]["sha256"]

    coco_file = models_root / "models" / "yolo8n_rawhead_int8.rknn"
    coco_file.parent.mkdir()
    coco_file.write_bytes(b"c")
    assert resolve_safe_model_path(
        "", profile="parking_counting_v1", app_dir=str(app_dir), extra_roots=[str(models_root)],
    ) == str(coco_file.resolve())

    for bad in (
        "../evil.rknn",
        "models/../../evil.rknn",
        "models\\yolov8n_zoo_int8.rv1126b.rknn",
        "models/not_rknn.onnx",
        "models/missing.rknn",
        str(outside),
        "models/escape.rknn",
        "models/x\x00.rknn",
    ):
        with pytest.raises(ConfigError):
            resolve_safe_model_path(bad, profile="edge_security_v1", app_dir=str(app_dir), extra_roots=[str(models_root)])

    with pytest.raises(ConfigError, match="unknown model"):
        resolve_catalog_model_classes(str(outside))
    custom_cls, custom_sha = resolve_catalog_model_classes(
        str(outside), labels_override={"2": "car", "3": "motorcycle", "5": "bus", "7": "truck"},
    )
    assert custom_sha == "" and custom_cls[2] == "car" and custom_cls[7] == "truck"
    with pytest.raises(ConfigError, match="non-empty labels_json"):
        resolve_catalog_model_classes(str(outside), labels_override={})

    # M1 + M10: state_dir containment and (site_id, stream_id) isolation.
    appdata = tmp_path / "appdata"
    good_state = resolve_safe_state_dir("", app_id="vision-generic", site_id="lot-a", stream_id="cam-0", appdata_dir=str(appdata))
    assert good_state == str((appdata / "vision-generic" / "parking-state" / "lot-a" / "cam-0").resolve())
    rel_state = resolve_safe_state_dir("custom-state", app_id="vision-generic", site_id="lot-a", stream_id="cam-0", appdata_dir=str(appdata))
    assert rel_state == str((appdata / "vision-generic" / "custom-state" / "lot-a" / "cam-0").resolve())
    esc_link = appdata / "vision-generic" / "esc-state"
    esc_link.parent.mkdir(parents=True, exist_ok=True)
    esc_link.symlink_to(tmp_path)
    for bad_state in ("../outside", "/tmp/evil-state", "a\\b", "a\x00b", "esc-state", "config.json", "config.json/sub"):
        with pytest.raises(ConfigError):
            resolve_safe_state_dir(bad_state, app_id="vision-generic", site_id="lot-a", stream_id="cam-0", appdata_dir=str(appdata))
