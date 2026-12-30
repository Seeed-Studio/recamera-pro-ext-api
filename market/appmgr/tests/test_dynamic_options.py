"""Tests for AppMgr dynamic `x-options_source` config_schema decoration."""
import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

from appmgr import server  # noqa: E402


def test_decorate_dynamic_options_running_apps_and_saved_stopped(monkeypatch):
    monkeypatch.setattr(
        server,
        "do_v1_apps",
        lambda: {
            "apps": [
                {"id": "builtin", "name": "AI Inference", "name_zh": "AI模型推理", "status": "running"},
                {"id": "open-vocabulary", "name": "Open Vocabulary", "name_zh": "开放词汇目标检测", "status": "running"},
                {"id": "motion-detect", "name": "Motion Detect", "name_zh": "移动检测", "status": "stopped"},
                {"id": "frigate-link", "name": "Frigate Link", "name_zh": "Frigate 联动", "status": "running"},
            ]
        },
    )
    payload = {
        "id": "frigate-link",
        "values": {"source_filter": ["builtin", "motion-detect"]},
        "config_schema": {
            "groups": [
                {
                    "key": "rules",
                    "items": [
                        {
                            "key": "source_filter",
                            "type": "array",
                            "default": [],
                            "x-options_source": "running_apps",
                        },
                        {
                            "key": "target_labels",
                            "type": "string",
                            "default": "*",
                        },
                    ],
                }
            ]
        },
    }

    monkeypatch.setattr(
        server,
        "_app_supported_labels",
        lambda aid: {
            "builtin": ["person", "car"],
            "open-vocabulary": ["helmet", "cup", "person"],
        }.get(aid, []),
    )
    decorated = server._decorate_dynamic_options("frigate-link", payload)
    # Original payload is not mutated
    assert "options" not in payload["config_schema"]["groups"][0]["items"][0]

    items = decorated["config_schema"]["groups"][0]["items"]
    opts = items[0]["options"]
    assert [o["value"] for o in opts] == ["builtin", "open-vocabulary", "motion-detect"]
    assert opts[0] == {"value": "builtin", "label": "AI Inference", "label_zh": "AI模型推理", "labels": ["person", "car"]}
    assert opts[1] == {"value": "open-vocabulary", "label": "Open Vocabulary", "label_zh": "开放词汇目标检测", "labels": ["helmet", "cup", "person"]}
    assert opts[2] == {"value": "motion-detect", "label": "Motion Detect (stopped)", "label_zh": "移动检测（已停止）", "labels": []}
    assert "options" not in items[1]


def test_dynamic_options_group_non_object_triggers(monkeypatch):
    apps_dir = Path(__file__).resolve().parents[3] / "apps"
    apps = []
    for app_id, status in (("open-vocabulary", "running"),
                           ("fall-detection", "stopped"),
                           ("motion-detect", "running")):
        manifest = json.loads((apps_dir / app_id / "manifest.json").read_text())
        apps.append({"id": app_id, "status": status, "manifest": manifest})
    apps.append({
        "id": "acousticslab",
        "status": "running",
        "acousticslab": {"head": {"labels": ["Dog barking", "_background_noise_", "background_noise"]}},
    })
    apps.append({
        "id": "door-monitor",
        "status": "running",
        "manifest": {"record_trigger": {"signals": [
            {"type": "event", "event_kind": "door_open"},
        ]}},
    })
    monkeypatch.setattr(server, "do_v1_apps", lambda: {"apps": apps})
    monkeypatch.setattr(server, "_app_supported_labels", lambda aid: {
        "open-vocabulary": ["helmet", "person"],
        "fall-detection": ["person"],
    }.get(aid, []))
    payload = {
        "values": {"source_filter": ["fall-detection"]},
        "config_schema": {"groups": [{"items": [{
            "key": "source_filter", "x-options_source": "running_apps",
        }]}]},
    }

    result = server._decorate_dynamic_options("frigate-link", payload)
    options = result["config_schema"]["groups"][0]["items"][0]["options"]
    by_id = {option["value"]: option for option in options}
    assert by_id["open-vocabulary"]["labels"] == ["helmet", "person"]
    assert "result_labels" not in by_id["open-vocabulary"]
    assert by_id["fall-detection"]["label"].endswith("(stopped)")
    assert by_id["fall-detection"]["result_labels"] == ["fall"]
    assert by_id["motion-detect"]["result_labels"] == ["motion"]
    assert by_id["acousticslab"]["labels"] == ["Dog barking"]
    assert "result_labels" not in by_id["acousticslab"]
    assert by_id["door-monitor"]["result_labels"] == ["door_open"]


def test_decorate_dynamic_options_noop_without_marker(monkeypatch):
    called = []
    monkeypatch.setattr(server, "do_v1_apps", lambda: called.append(1) or {"apps": []})
    payload = {
        "id": "other-app",
        "values": {"confidence": 0.5},
        "config_schema": {
            "groups": [{"key": "det", "items": [{"key": "confidence", "type": "number", "default": 0.5}]}]
        },
    }
    out = server._decorate_dynamic_options("other-app", payload)
    assert out is payload
    assert called == []


def test_attribute_fields_use_the_result_manifest(monkeypatch):
    app_dir = Path(__file__).resolve().parents[3] / "apps" / "face-analysis"
    manifest = json.loads((app_dir / "manifest.json").read_text())
    monkeypatch.setattr(server, "do_v1_apps", lambda: {
        "apps": [{"id": "face-analysis", "status": "running", "manifest": manifest}],
    })
    monkeypatch.setattr(server, "_app_supported_labels", lambda aid: ["face"])
    payload = {"config_schema": {"groups": [{"items": [
        {"key": "source_filter", "x-options_source": "running_apps"},
        {"key": "attribute_rules", "type": "array"},
    ]}]}}

    items = server._decorate_dynamic_options("frigate-link", payload)["config_schema"]["groups"][0]["items"]
    fields = {field["key"]: field["type"] for field in items[0]["options"][0]["attribute_fields"]}
    assert fields["age"] == "string"
    assert fields["stable"] == "boolean"
    assert fields["age_conf"] == "number"
    assert "box" not in fields
    assert "demographics_age" not in fields
