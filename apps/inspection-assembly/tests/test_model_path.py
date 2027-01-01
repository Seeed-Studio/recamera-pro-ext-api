import importlib.util
import json
import sys
from pathlib import Path

import pytest


APP_DIR = Path(__file__).parents[1]
_old_rtsp = sys.modules.pop("rtsp_source", None)
sys.path.insert(0, str(APP_DIR))
try:
    spec = importlib.util.spec_from_file_location("inspection_assembly_app_under_test",
                                                  APP_DIR / "app.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    from core_inspection.sources import redact_uri
finally:
    sys.path.remove(str(APP_DIR))
    sys.modules.pop("rtsp_source", None)
    if _old_rtsp is not None:
        sys.modules["rtsp_source"] = _old_rtsp


def test_default_is_bundled_path_and_manifest_has_no_legacy_default():
    app = module.QualityInspectionApp()
    app._manifest = json.loads((APP_DIR / "manifest.json").read_text(encoding="utf-8"))
    app._bind_params({})
    assert app.model_path == module.DEFAULT_MODEL_PATH
    assert "/userdata/local/models/inspection-assembly/" not in json.dumps(app._manifest)


@pytest.mark.skipif(not module.CLASSES, reason="this app has no bundled model")
def test_explicit_config_path_overrides_bundled_default(tmp_path):
    app = module.QualityInspectionApp()
    app._manifest = json.loads((APP_DIR / "manifest.json").read_text(encoding="utf-8"))
    custom = str(tmp_path / "custom.rknn")
    app._bind_params({"model_path": custom})
    assert app.model_path == custom


def test_cleared_config_restores_bundled_path():
    assert module.resolve_model_path("") == module.DEFAULT_MODEL_PATH
    assert module.resolve_model_path("   ") == module.DEFAULT_MODEL_PATH
    assert module.resolve_model_path(None) == module.DEFAULT_MODEL_PATH


def test_exact_legacy_default_migrates_when_missing(tmp_path):
    bundled = tmp_path / "bundled.rknn"
    bundled.write_bytes(b"model")
    legacy = str(tmp_path / "missing-legacy.rknn")
    assert module.resolve_model_path(legacy, bundled_path=str(bundled),
                                    legacy_path=legacy) == str(bundled)


def test_custom_missing_path_is_not_silently_replaced(tmp_path):
    bundled = tmp_path / "bundled.rknn"
    bundled.write_bytes(b"model")
    custom = str(tmp_path / "custom.rknn")
    assert module.resolve_model_path(custom, bundled_path=str(bundled),
                                    legacy_path=str(tmp_path / "legacy.rknn")) == custom


def test_existing_legacy_path_is_not_migrated(tmp_path):
    bundled = tmp_path / "bundled.rknn"
    bundled.write_bytes(b"model")
    legacy = tmp_path / "legacy.rknn"
    legacy.write_bytes(b"old")
    assert module.resolve_model_path(str(legacy), bundled_path=str(bundled),
                                    legacy_path=str(legacy)) == str(legacy)


def test_missing_bundled_model_does_not_fallback(tmp_path):
    legacy = str(tmp_path / "missing-legacy.rknn")
    bundled = str(tmp_path / "missing-bundled.rknn")
    assert module.resolve_model_path(legacy, bundled_path=bundled,
                                    legacy_path=legacy) == legacy


@pytest.mark.parametrize("url", ["http://cam/live.flv", "RTMP://cam/live", " udp://0.0.0.0:5000"])
def test_network_address_other_than_rtsp_stops_the_start(url):
    app = module.QualityInspectionApp()
    app.stream_url = url
    with pytest.raises(SystemExit, match="取帧地址只支持 rtsp://"):
        app.build_config()


@pytest.mark.parametrize("url", [module.DEFAULT_STREAM_URL, "RTSP://user:pw@cam/1",
                                 "/userdata/clip.mp4", "file:///userdata/clip.mp4"])
def test_rtsp_and_local_files_are_accepted(url):
    app = module.QualityInspectionApp()
    app.stream_url = url
    assert app.build_config()["sources"][0]["uri"] == url


@pytest.mark.parametrize("url", [module.DEFAULT_STREAM_URL, "rtsp://user:pw@192.168.1.9/live"])
def test_delay_is_checked_unless_turned_off(url):
    app = module.QualityInspectionApp()
    app.stream_url = url
    assert app.build_config()["sources"][0]["delay_check"] is True
    app.delay_check = False
    assert app.build_config()["sources"][0]["delay_check"] is False


@pytest.mark.parametrize("url", ["rtsp://admin:s3cret@cam/1", "rtsp://admin:my s3cret@cam/1"])
def test_start_log_has_no_password(monkeypatch, caplog, url):
    app = module.QualityInspectionApp()
    app.stream_url = url
    app._model = module.DeviceModel(path="/m.rknn", classes=("spur",), size=640, onnx_sha256="")
    app._service = type("Service", (), {"run": lambda self: {
        "status": "ok", "frames_processed": 1, "ng_frames": 0, "uptime_s": 1}})()
    monkeypatch.setattr(app, "_install_stop_handlers", lambda: None)
    with caplog.at_level("INFO"):
        app.run()
    assert "cam/1" in caplog.text and "s3cret" not in caplog.text
    assert "my" not in caplog.text


def test_space_in_the_password_is_encoded():
    """ffmpeg decodes it again. With a plain space the log would show the password."""
    app = module.QualityInspectionApp()
    app.stream_url = " rtsp://admin:my s3cret@cam/1 "
    [source] = app.build_config()["sources"]
    assert source["uri"] == "rtsp://admin:my%20s3cret@cam/1"
    assert redact_uri(source["uri"]) == "rtsp://***@cam/1"
    app.stream_url = "/userdata/my clip.mp4"
    assert app.build_config()["sources"][0]["uri"] == "/userdata/my clip.mp4"
