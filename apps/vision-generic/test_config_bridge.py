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
    ConfigError,
    build_vb_config,
    is_valid_topic_segment,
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
