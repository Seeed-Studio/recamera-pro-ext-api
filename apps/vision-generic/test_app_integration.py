"""Integration tests for decoder, real App.emit OSD cap, preview auth/cookie/cache, and reload atomicity."""
from __future__ import annotations

import http.cookiejar, json, sys, urllib.error, urllib.request
from pathlib import Path
from types import SimpleNamespace

import numpy as np
import pytest

APP_DIR = Path(__file__).resolve().parent
if str(APP_DIR) not in sys.path:
    sys.path.insert(0, str(APP_DIR))

from app import OSD_MAX_BYTES, VisionGenericApp
from config_bridge import ConfigError
from decoder import LetterboxGeom, decode_outputs
from preview_server import FrameStore, start_preview_server
from vb_algo_ctypes import load_library


def _require_native_so() -> None:
    try:
        load_library()
    except OSError as exc:
        pytest.skip(f"bundled libvb_algo_c.so unavailable on this host arch: {exc}")


class _Reg(list):
    @property
    def det(self):
        return self[0]


def _make_stub_model(path: Path):
    return SimpleNamespace(id="det", path=str(path), infer=lambda x: [np.zeros((1, 6, 8400), dtype=np.float32)], release=lambda: None)


def test_decoder_single_split_and_zoo_heads():
    geom = LetterboxGeom.fit(1280, 720, 640, 640, align=0)
    single = np.zeros((1, 6, 8400), dtype=np.float32)
    single[0, :4, 10] = [320.0, 320.0, 128.0, 128.0]
    single[0, 5, 10] = 0.9
    d1 = decode_outputs([single], geom, conf_thr=0.35, iou_thr=0.45)
    assert len(d1) == 1 and d1[0]["class_id"] == 1
    assert np.allclose(d1[0]["frame_norm"], [0.5, 0.5, 128 / 640, 128 / 360], atol=1e-4)
    d2 = decode_outputs([single[:, :4, :], single[:, 4:, :]], geom, conf_thr=0.35, iou_thr=0.45)
    assert len(d2) == 1 and np.allclose(d2[0]["frame_norm"], d1[0]["frame_norm"], atol=1e-6)
    outputs = []
    for gh in (80, 40, 20):
        box, cls = np.zeros((1, 64, gh, gh), dtype=np.float32), np.zeros((1, 80, gh, gh), dtype=np.float32)
        if gh == 20:
            cls[0, 0, 10, 10] = 0.85
        outputs.extend([box, cls, np.zeros((1, 1, gh, gh), dtype=np.float32)])
    d3 = decode_outputs(outputs, geom, conf_thr=0.35, iou_thr=0.45, classes_filter=[0])
    assert len(d3) == 1 and d3[0]["class_id"] == 0 and d3[0]["score"] == pytest.approx(0.85)


def test_real_app_emit_osd_payload_stays_within_64kb(tmp_path):
    _require_native_so()
    model_file = tmp_path / "m.rknn"
    model_file.write_bytes(b"fake-rknn")
    emitted = []
    sink = SimpleNamespace(set_frame_size=lambda w, h: None, emit=lambda payload, ts: emitted.append(payload), close=lambda: None, on_config_reload=lambda c: None)
    app = VisionGenericApp()
    app._manifest = {"models": [{"id": "det", "classes": ["person"]}], "render": {"schema_version": 1, "boxes": {"label": "track_id"}}}
    app.models = _Reg([_make_stub_model(model_file)])
    app._pre_size = 640
    app.setup({"profile": "esk_hub_v1", "preview_port": 0, "stream_id": "cam-real"})
    app._rt = {"src": None, "sink": sink, "own_sink": False}
    app._warmed, app._t_frame0, app._t_infer = True, 1.0, 123.456789
    try:
        big = [{"box": [1.0, 2.0, 30.0, 40.0], "cls": 0, "cls_name": "person", "score": 0.9, "track_id": i} for i in range(1500)]
        app._emit_osd(big, 10.0, 10.0)
        assert len(emitted) == 1 and emitted[0]["stream_id"] == "cam-real"
        assert len(json.dumps(emitted[0], separators=(",", ":")).encode("utf-8")) <= OSD_MAX_BYTES
    finally:
        app.finish()


def test_app_model_frame_selection_restart_guard_and_native_rollback(tmp_path):
    _require_native_so()
    model_file = tmp_path / "m.rknn"
    model_file.write_bytes(b"fake-rknn")
    app = VisionGenericApp()
    app._manifest = {"models": [{"id": "det", "classes": ["smoke", "fire"]}]}
    app.models = _Reg([_make_stub_model(model_file)])
    app._pre_size = 640
    app.setup({"profile": "fire_smoke_v1", "preview_port": 0, "device_id": "d1"})
    try:
        assert app.model_frame == "hw-direct"
        assert app._apply_validated_reload({"confidence": 0.55}) is True and app.confidence == 0.55
        # R4 M4: live classes_filter reload updates derived fire_smoke debounce classes cleanly.
        assert app._apply_validated_reload({"classes_filter": "1"}) is True
        assert app._vb_config["streams"][0]["options"]["analyzers"][0]["config"]["classes"] == [1]
        # R3 Major 6 + Minor 1: None and restart-only analyzer edits rejected.
        assert app._apply_validated_reload(None) is False
        assert app._apply_validated_reload({"window_size": 12}) is False
        assert app._vb_config["streams"][0]["options"]["analyzers"][0]["config"]["window_size"] == 8
        assert app._apply_validated_reload("not-a-dict") is False
        assert app._apply_validated_reload({"preview_token": "new-tok"}) is False
        assert app._apply_validated_reload({"confidence": 9.9, "labels_json": "{bad"}) is False
        assert app.confidence == 0.55
        app.finish()
        # R4 M1: explicit analyzers_json changing min_confidence is rejected as restart-only.
        exp_an = json.dumps([{"name": "temporal_debounce", "config": {"window_size": 4, "min_hits": 2, "min_confidence": 0.35, "cooldown_s": 1.0, "classes": [0, 1]}}])
        exp_an2 = json.dumps([{"name": "temporal_debounce", "config": {"window_size": 4, "min_hits": 2, "min_confidence": 0.90, "cooldown_s": 1.0, "classes": [0, 1]}}])
        app.models = _Reg([_make_stub_model(model_file)])
        app.setup({"profile": "fire_smoke_v1", "preview_port": 0, "analyzers_json": exp_an})
        assert app._apply_validated_reload({"analyzers_json": exp_an2}) is False
        app.finish()

        # N11: Verify actual native C pipeline behavior is unchanged after failed multi-analyzer reload!
        two = json.dumps([
            {"name": "temporal_debounce", "config": {"window_size": 4, "min_hits": 2, "cooldown_s": 1.0}},
            {"name": "count_threshold", "config": {"max_count": 3, "hold_s": 1.0}},
        ])
        app.models = _Reg([_make_stub_model(model_file)])
        app.setup({"profile": "vb_default", "preview_port": 0, "analyzers_json": two})
        bad_second = json.dumps([
            {"name": "temporal_debounce", "config": {"window_size": 10, "min_hits": 1, "cooldown_s": 0.0}},
            {"name": "count_threshold", "config": {"max_count": -1, "hold_s": 1.0}},
        ])
        old_pipe = app._pipeline
        assert app._apply_validated_reload({"analyzers_json": bad_second}) is False
        assert app._pipeline is old_pipe
        det = [{"cx": 0.5, "cy": 0.5, "w": 0.1, "h": 0.1, "score": 0.9, "class_id": 1}]
        r1 = app._pipeline.step(seq=1, wall_ms=0.0, t_mono_s=0.0, src_w=640, src_h=640, model_w=640, model_h=640, detections=det)
        # If first analyzer had mutated to min_hits=1, frame 1 would already be active=True!
        assert r1["states"]["temporal_debounce"]["active"] is False
    finally:
        app.finish()

    app_esk = VisionGenericApp()
    app_esk._manifest = {"models": [{"id": "det", "classes": "coco80"}]}  # R4 M5: Kit built-in table name
    app_esk.models = _Reg([_make_stub_model(model_file)])
    app_esk._pre_size = 640
    with pytest.raises(ConfigError, match="fire/smoke model"):
        app_esk.setup({"profile": "fire_smoke_v1", "preview_port": 0})
    app_esk.setup({"profile": "esk_hub_v1", "preview_port": 0, "device_id": "d2"})
    try:
        assert app_esk.model_frame == "hw" and app_esk.health()["decode"] == "sw"
    finally:
        app_esk.finish()


def test_preview_server_auth_cookie_non_ascii_and_counting_cache(monkeypatch):
    import preview_server
    calls = {"n": 0}
    def _counting_enc(rgb, max_bytes=204800):
        calls["n"] += 1
        return bytes(b"\xff\xd8\xff\xe0" + str(calls["n"]).encode() + b"\xff\xd9")
    monkeypatch.setattr(preview_server, "encode_jpeg", _counting_enc)
    store = FrameStore()
    store.put(np.full((64, 64, 3), 80, dtype=np.uint8))
    with pytest.raises(ValueError, match="auth_token"):
        start_preview_server(store, "cam-0", "0.0.0.0", 0)
    srv = start_preview_server(store, "cam-0", "127.0.0.1", 0, auth_token="secret-tok")
    try:
        port = srv.server_address[1]
        # N9: non-ASCII token returns 401 without crashing.
        with pytest.raises(urllib.error.HTTPError) as exc:
            urllib.request.urlopen(urllib.request.Request(f"http://127.0.0.1:{port}/preview/cam-0.jpg?token=%E4%B8%AD%E6%96%87"), timeout=3)
        assert exc.value.code == 401
        # N3: /live/cam-0?token=... sets HttpOnly cookie so subsequent /preview/cam-0.jpg succeeds!
        cj = http.cookiejar.CookieJar()
        opener = urllib.request.build_opener(urllib.request.HTTPCookieProcessor(cj))
        with opener.open(f"http://127.0.0.1:{port}/live/cam-0?token=secret-tok", timeout=3) as resp:
            assert resp.status == 200 and "HttpOnly" in resp.headers.get("Set-Cookie", "")
        with opener.open(f"http://127.0.0.1:{port}/preview/cam-0.jpg", timeout=3) as resp:
            assert resp.status == 200 and resp.headers.get("Access-Control-Allow-Origin") is None
            b1 = resp.read()
        with opener.open(f"http://127.0.0.1:{port}/preview/cam-0.jpg", timeout=3) as resp:
            b2 = resp.read()
        assert b1 == b2 and b1.startswith(b"\xff\xd8") and calls["n"] == 1  # N11: encoded exactly once!
        # R18-m1: Bearer-authenticated /live sets HttpOnly cookie so subsequent /preview succeeds.
        cj_b = http.cookiejar.CookieJar()
        op_b = urllib.request.build_opener(urllib.request.HTTPCookieProcessor(cj_b))
        req_b = urllib.request.Request(f"http://127.0.0.1:{port}/live/cam-0", headers={"Authorization": "Bearer secret-tok"})
        with op_b.open(req_b, timeout=3) as resp:
            assert resp.status == 200 and "HttpOnly" in resp.headers.get("Set-Cookie", "")
        with op_b.open(f"http://127.0.0.1:{port}/preview/cam-0.jpg", timeout=3) as resp:
            assert resp.status == 200 and resp.read() == b1
    finally:
        srv.shutdown()


def test_declared_model_classes_resolves_against_app_dir_not_model_parent(tmp_path):
    _require_native_so()
    app_root = tmp_path / "pkg"
    nested_dir = app_root / "models" / "fire"
    nested_dir.mkdir(parents=True)
    (app_root / "models" / "labels.txt").write_text("smoke\nfire\n", encoding="utf-8")
    nested_model = nested_dir / "model.rknn"
    nested_model.write_bytes(b"fake-rknn")
    ext_dir = tmp_path / "external"
    ext_dir.mkdir()
    ext_model = ext_dir / "override.rknn"
    ext_model.write_bytes(b"fake-rknn")

    manifest = {"models": [{"id": "det", "classes": "models/labels.txt"}]}
    for model_path in (nested_model, ext_model):
        app = VisionGenericApp()
        app._manifest = manifest
        app._bind_class_names(manifest["models"], str(app_root))
        app.models = _Reg([_make_stub_model(model_path)])
        app._pre_size = 640
        app.setup({"profile": "fire_smoke_v1", "preview_port": 0})
        try:
            assert app._declared_model_classes() == ["smoke", "fire"]
        finally:
            app.finish()

    # Wrong labels file in app_root must reject fire_smoke_v1 even with nested model path.
    (app_root / "models" / "labels.txt").write_text("person\ncar\n", encoding="utf-8")
    app_bad = VisionGenericApp()
    app_bad._manifest = manifest
    app_bad._bind_class_names(manifest["models"], str(app_root))
    app_bad.models = _Reg([_make_stub_model(nested_model)])
    app_bad._pre_size = 640
    with pytest.raises(ConfigError, match="fire/smoke model"):
        app_bad.setup({"profile": "fire_smoke_v1", "preview_port": 0})


def test_disjoint_debounce_and_filter_rejected_and_official_health_reported(tmp_path, caplog):
    _require_native_so()
    model_file = tmp_path / "m.rknn"
    model_file.write_bytes(b"fake-rknn")
    app = VisionGenericApp()
    app._manifest = {"models": [{"id": "det", "classes": ["smoke", "fire"]}]}
    app.models = _Reg([_make_stub_model(model_file)])
    app._pre_size = 640
    disjoint_an = json.dumps([{"name": "temporal_debounce", "config": {"classes": [0], "window_size": 1, "min_hits": 1, "cooldown_s": 0.0}}])
    with pytest.raises(ConfigError, match="disjoint"):
        app.setup({"profile": "fire_smoke_v1", "preview_port": 0, "classes_filter": "1", "analyzers_json": disjoint_an})

    app.models = _Reg([_make_stub_model(model_file)])
    app.setup({"profile": "fire_smoke_v1", "preview_port": 0, "classes_filter": "0,1", "analyzers_json": disjoint_an})
    try:
        caplog.clear()
        assert app._apply_validated_reload({"classes_filter": "1", "analyzers_json": disjoint_an}) is False
        assert "disjoint" in caplog.text
        assert app._vb_config["streams"][0]["options"]["classes_filter"] == [0, 1]
        # R6-m1: OfficialFrameSource-shaped _rga/_rga_decided/prefer_rga states.
        app._rt = {"src": SimpleNamespace(_rga_decided=False, _rga=None, prefer_rga=True, close=lambda: None)}
        h = app.health()
        assert h["decode"] == "sw" and h["fallback_active"] is False and h["preprocess"] == "unknown"
        app._rt = {"src": SimpleNamespace(_rga_decided=True, _rga=object(), prefer_rga=True, close=lambda: None)}
        h = app.health()
        assert h["decode"] == "hw" and h["fallback_active"] is False and h["preprocess"] == "rga"
        app._rt = {"src": SimpleNamespace(_rga_decided=True, _rga=object(), prefer_rga=True, direct_preprocess=False, hw_roi=False, hw_letterbox=False, close=lambda: None)}
        h = app.health()
        assert h["decode"] == "hw" and h["fallback_active"] is True and h["preprocess"] == "rga-full-rgb-cpu-letterbox"
        assert app._stream_state == "reconnecting"
        app._rt = {"src": SimpleNamespace(_rga_decided=True, _rga=None, prefer_rga=True, close=lambda: None)}
        h = app.health()
        assert h["decode"] == "sw" and h["fallback_active"] is True and h["preprocess"] == "opencv-fallback"
        app._rt = {"src": SimpleNamespace(_rga_decided=True, _rga=None, prefer_rga=False, close=lambda: None)}
        h = app.health()
        assert h["decode"] == "sw" and h["fallback_active"] is False and h["preprocess"] == "opencv"
        app.finish()
        # R9-M3: esk_device_v1 selects hw mode even when preview_port=0 so evidence snapshots work.
        app.models = _Reg([_make_stub_model(model_file)])
        app._manifest = {"models": [{"id": "det", "classes": ["person"]}]}
        app.setup({"profile": "esk_device_v1", "preview_port": 0})
        assert app.model_frame == "hw"
        # R11-m2: inference_ms excludes preprocessing time while pipeline_ms includes it.
        import time as _time
        captured = []
        app._profile.emit_frame = lambda ctx: captured.append(ctx) or []
        app._profile.publish_status_if_due = lambda: None
        app._emit_osd = lambda *a, **kw: None
        app.pre = lambda fr: (_time.sleep(0.03), SimpleNamespace(data=np.zeros((1, 640, 640, 3), dtype=np.uint8)))[1]
        app._step_frame(SimpleNamespace(w=640, h=640, pts=1.0, data=np.zeros((640, 640, 3), dtype=np.uint8)), 1)
        assert len(captured) == 1
        assert captured[0].pipeline_ms >= 25.0 and captured[0].inference_ms < 20.0
        # R14-M2 + R15-M1: override survives omitted/null AND stale reloads; explicit change clears it.
        assert app._set_conf_threshold("cam-0", 0.8) is True
        assert app._apply_validated_reload({"iou": 0.55}) is True
        assert app._apply_validated_reload({"confidence": None, "iou": 0.50}) is True
        assert app._apply_validated_reload({"confidence": 0.35, "iou": 0.55}) is True
        assert app.confidence == 0.8 and app._vb_config["backend"]["score_threshold"] == 0.8
        # Explicit confidence change in config clears the override and takes effect.
        assert app._apply_validated_reload({"confidence": 0.42, "iou": 0.55}) is True
        assert app.confidence == 0.42 and app._vb_config["backend"]["score_threshold"] == 0.42
        # R16-M1 + R17-M1 + R18-M1 + R19-M1: strict single-read reload preserves active config on stat/open/JSON errors.
        from kit import config as _cfg
        import builtins
        app_root_cfg = tmp_path / "appdata"
        (app_root_cfg / app.id).mkdir(parents=True, exist_ok=True)
        uc_file = app_root_cfg / app.id / "config.json"
        orig_appdata, orig_eff = _cfg.appdata_root, _cfg.effective_config
        orig_open = builtins.open
        eff_called = []
        try:
            _cfg.appdata_root = lambda: str(app_root_cfg)
            _cfg.effective_config = lambda d, m=None: eff_called.append(1) or {"confidence": 0.35, "iou": 0.50}
            assert app._apply_validated_reload({"confidence": 0.60, "iou": 0.55}) is True
            assert app._set_conf_threshold("cam-0", 0.80) is True
            uc_file.write_text(json.dumps({"iou": 0.50}), encoding="utf-8")
            app._reload_flag = True
            app._maybe_reload()
            assert eff_called == []
            assert app.confidence == 0.80 and app._vb_config["backend"]["score_threshold"] == 0.80
            ver_before = app._config_version
            # Malformed JSON must NOT reset iou/confidence or bump _config_version.
            uc_file.write_text("{corrupt", encoding="utf-8")
            app._reload_flag = True
            app._maybe_reload()
            assert app._config_version == ver_before and app.iou == 0.50 and app.confidence == 0.80
            # Stat-time / open-time PermissionError must NOT fall back to manifest defaults.
            def _deny_open(path, *a, **kw):
                if str(path) == str(uc_file):
                    raise PermissionError("denied")
                return orig_open(path, *a, **kw)
            builtins.open = _deny_open
            app._reload_flag = True
            app._maybe_reload()
            builtins.open = orig_open
            assert app._config_version == ver_before and app.iou == 0.50 and app.confidence == 0.80
            uc_file.write_text(json.dumps({"confidence": 0.45, "iou": 0.50}), encoding="utf-8")
            app._reload_flag = True
            app._maybe_reload()
            assert app.confidence == 0.45 and app._vb_config["backend"]["score_threshold"] == 0.45
        finally:
            builtins.open = orig_open
            _cfg.appdata_root, _cfg.effective_config = orig_appdata, orig_eff
        # R17-M4: failed native reconfigure() must NOT contaminate _persisted_conf.
        app.finish()
        app.models = _Reg([_make_stub_model(model_file)])
        app._manifest = {"models": [{"id": "det", "classes": ["smoke", "fire"]}]}
        app.setup({"profile": "fire_smoke_v1", "preview_port": 0, "confidence": 0.60})
        from vb_algo_ctypes import VbAlgoError
        orig_reconf = app._pipeline.reconfigure
        def _boom(*a, **kw):
            raise VbAlgoError("simulated failure")
        app._pipeline.reconfigure = _boom
        assert app._apply_validated_reload({"confidence": 0.45, "classes_filter": "1"}) is False
        app._pipeline.reconfigure = orig_reconf
        assert app.confidence == 0.60 and app._persisted_conf == 0.60
        assert app._apply_validated_reload({"iou": 0.52}) is True
        assert app.confidence == 0.60 and app._vb_config["backend"]["score_threshold"] == 0.60
        # R14-M3 + R15-m2: stale stream reports reconnecting AND fps=0.0.
        now_m = _time.monotonic()
        app._last_frame_mono = now_m - 0.1
        app._frame_times.clear()
        app._frame_times.extend([now_m - 0.2, now_m - 0.1])
        assert app._current_stream_state() == "running" and app.measured_fps() > 0.0
        app._last_frame_mono = now_m - 10.0
        assert app._current_stream_state() == "reconnecting" and app.measured_fps() == 0.0
        hb_calls = []
        app._profile.publish_status_if_due = lambda: hb_calls.append(1)
        app._vb_config["mqtt"]["status_interval_s"] = 1.0
        app._hb_stop.clear()
        import threading as _th
        hb = _th.Thread(target=app._run_heartbeat, daemon=True)
        hb.start()
        _time.sleep(0.35)
        app._hb_stop.set()
        hb.join(timeout=1.0)
        assert len(hb_calls) >= 1
    finally:
        app.finish()


def test_multimodel_selection_and_fail_closed_portable(tmp_path, monkeypatch):
    """Portable (no native .so required) tests for B1/B2/M1/M2/M3/M11/M12 guards."""
    import hashlib
    import app as app_mod
    import config_checks

    app_dir = tmp_path / "pkg"
    models_dir = app_dir / "models"
    shared_dir = tmp_path / "shared_models"
    models_dir.mkdir(parents=True)
    shared_dir.mkdir()
    monkeypatch.setenv("APPMGR_MODELS_DIR", str(shared_dir))
    monkeypatch.setenv("APPMGR_APPDATA_DIR", str(tmp_path / "appdata"))

    files = {
        "yolov8n_zoo_int8.rv1126b.rknn": b"fake-person-rknn",
        "fire_smoke_yolo11n.rv1126b.int8.rknn": b"fake-fs-rknn",
        "yolo8n_rawhead_int8.rknn": b"fake-coco-rknn",
    }
    patched_catalog = {}
    for fname, body in files.items():
        (models_dir / fname).write_bytes(body)
        patched_catalog[fname] = {
            "classes": config_checks.MODEL_CATALOG[fname]["classes"],
            "sha256": hashlib.sha256(body).hexdigest(),
        }
    monkeypatch.setattr(config_checks, "MODEL_CATALOG", patched_catalog)

    pipe_calls = []

    class _StubPipe:
        def __init__(self, cfg):
            pipe_calls.append(self)
            self.cfg = cfg
            self.closed = False
        def step(self, **kw): return {"tracks": [], "removed": [], "events": [], "states": {}}
        def reconfigure(self, *a): pass
        def close(self): self.closed = True

    monkeypatch.setattr(app_mod, "VbPipeline", _StubPipe)

    loads = []

    def _new_app():
        a = VisionGenericApp()
        a._manifest = {"models": []}
        a._bind_class_names([], str(app_dir))
        a._load_model = lambda p: loads.append(p) or SimpleNamespace(infer=lambda x: [], release=lambda: None)
        return a

    # B1: explicit empty labels_json "{}" must NOT inherit profile defaults for a non-catalog model.
    custom = models_dir / "custom_fs.rknn"
    custom.write_bytes(b"custom-fs")
    loads.clear()
    with pytest.raises(ConfigError, match="non-empty labels_json"):
        _new_app().setup({"profile": "fire_smoke_v1", "model_path": "models/custom_fs.rknn", "labels_json": "{}"})
    assert loads == []

    # B2: flat model_sha256 conflict is NOT dropped when vb_config_json omits backend.model_sha256.
    vb_ov = {
        "schema": "vb.config/1", "device_id": "d1",
        "backend": {"name": "recamera_pro", "model_path": "models/yolov8n_zoo_int8.rv1126b.rknn"},
        "mqtt": {"host": "", "port": 1883, "topic_root": "sensecraft/security/d1"},
        "streams": [{"stream_id": "cam-0", "url": "recamera://frame.sock", "options": {"analyzers": []}}],
        "app": {"module": "x:Y", "options": {"labels": {"0": "person"}, "output": {"profile": "edge_security_v1"}}},
    }
    loads.clear()
    with pytest.raises(ConfigError, match="conflicts with catalog digest"):
        _new_app().setup({"model_sha256": "0" * 64, "vb_config_json": json.dumps(vb_ov)})
    assert loads == []

    # M3: reloading identical vb_config_json succeeds because backend.model_path remains logical.
    a_ov = _new_app()
    a_ov.setup({"vb_config_json": json.dumps(vb_ov)})
    try:
        assert a_ov._vb_config["backend"]["model_path"] == "models/yolov8n_zoo_int8.rv1126b.rknn"
        assert a_ov._apply_validated_reload({"vb_config_json": json.dumps(vb_ov)}) is True
    finally:
        a_ov.finish()

    # M1: escaping state_dir fails closed before _load_model.
    lc_an = json.dumps([{"name": "line_cross", "config": {"lines": [{"id": "g", "a": [0.0, 0.5], "b": [1.0, 0.5]}]}}])
    loads.clear()
    with pytest.raises(ConfigError, match="state_dir"):
        _new_app().setup({"profile": "parking_counting_v1", "state_dir": "../escape", "analyzers_json": lc_an})
    assert loads == []

    # R2-M2 + R3-M2: state_dir="config.json" rejected even when config.json does NOT exist yet!
    loads.clear()
    with pytest.raises(ConfigError, match="reserved appdata"):
        _new_app().setup({"profile": "parking_counting_v1", "state_dir": "config.json", "analyzers_json": lc_an})
    assert loads == []
    # R3-M3: invalid preview_token fails BEFORE _load_model.
    loads.clear()
    with pytest.raises(ConfigError, match="preview_token"):
        _new_app().setup({"profile": "edge_security_v1", "preview_port": 8123, "preview_token": "bad;token"})
    assert loads == []
    # R3-M1: public start(model_path=...) routes --model through setup() validation BEFORE _load_model runs!
    loads.clear()
    a_start = _new_app()
    with pytest.raises(ConfigError, match="capacity"):
        a_start.start(
            model_path="models/yolov8n_zoo_int8.rv1126b.rknn",
            app_dir=str(app_dir),
            manifest={"id": "vision-generic", "models": []},
            config={"profile": "edge_security_v1", "capacity": "bad"},
        )
    assert loads == []
    # R4-M1: combined --model + vb_config_json with traversal in backend.model_path fails BEFORE _load_model.
    bad_mp_ov = json.loads(json.dumps(vb_ov))
    bad_mp_ov["backend"]["model_path"] = "../yolov8n_zoo_int8.rv1126b.rknn"
    loads.clear()
    with pytest.raises(ConfigError, match="traversal"):
        _new_app().start(
            model_path="models/yolov8n_zoo_int8.rv1126b.rknn",
            app_dir=str(app_dir),
            manifest={"id": "vision-generic", "models": []},
            config={"vb_config_json": json.dumps(bad_mp_ov)},
        )
    assert loads == []

    # R2-m1: KeyboardInterrupt during _load_model closes native pipeline unconditionally.
    pipe_calls.clear()
    a_int = _new_app()
    a_int._load_model = lambda p: (_ for _ in ()).throw(KeyboardInterrupt())
    with pytest.raises(KeyboardInterrupt):
        a_int.setup({"profile": "edge_security_v1"})
    assert len(pipe_calls) == 1 and pipe_calls[0].closed is True and a_int._pipeline is None

    # M11: vb_default still selects person model so 0.1.0 pinned person SHA-256 continues to work.
    loads.clear()
    a_vbd = _new_app()
    a_vbd.setup({"profile": "vb_default", "model_sha256": patched_catalog["yolov8n_zoo_int8.rv1126b.rknn"]["sha256"]})
    try:
        assert len(loads) == 1 and Path(loads[0]).name == "yolov8n_zoo_int8.rv1126b.rknn"
    finally:
        a_vbd.finish()

    # M12 + R2-M3: Kit --model fallback resolves catalog classes and enforces digest conflicts!
    from kit.app import ModelRegistry, _ModelHandle
    for fname, prof_name, extra in (
        ("fire_smoke_yolo11n.rv1126b.int8.rknn", "fire_smoke_v1", {}),
        ("yolo8n_rawhead_int8.rknn", "parking_slots_v1", {"analyzers_json": json.dumps([{"name": "slot_coverage", "config": {"slots": [{"id": "s1", "polygon": [[0.1, 0.1], [0.4, 0.1], [0.4, 0.5], [0.1, 0.5]]}]}}])}),
    ):
        a_cli = VisionGenericApp()
        a_cli._manifest = {"models": []}
        a_cli._bind_class_names([], str(app_dir))
        reg = ModelRegistry()
        reg._register("model", _ModelHandle("model", str(models_dir / fname), a_cli, SimpleNamespace(infer=lambda x: [], release=lambda: None)), ("first",))
        a_cli.models = reg
        a_cli.setup({"profile": prof_name, **extra})
        try:
            assert a_cli._model_handle is reg[0]
        finally:
            a_cli.finish()
    a_cli_bad = VisionGenericApp()
    a_cli_bad._manifest = {"models": []}
    a_cli_bad._bind_class_names([], str(app_dir))
    reg_bad = ModelRegistry()
    reg_bad._register("model", _ModelHandle("model", str(models_dir / "fire_smoke_yolo11n.rv1126b.int8.rknn"), a_cli_bad, SimpleNamespace(infer=lambda x: [], release=lambda: None)), ("first",))
    a_cli_bad.models = reg_bad
    with pytest.raises(ConfigError, match="conflicts with catalog digest"):
        a_cli_bad.setup({"profile": "fire_smoke_v1", "model_sha256": "0" * 64})


def test_multimodel_selection_and_fail_closed_security(tmp_path, monkeypatch):
    _require_native_so()
    import hashlib
    import config_checks

    app_dir = tmp_path / "pkg"
    models_dir = app_dir / "models"
    shared_dir = tmp_path / "shared_models"
    models_dir.mkdir(parents=True)
    shared_dir.mkdir()
    monkeypatch.setenv("APPMGR_MODELS_DIR", str(shared_dir))
    monkeypatch.setenv("APPMGR_APPDATA_DIR", str(tmp_path / "appdata"))

    files = {
        "yolov8n_zoo_int8.rv1126b.rknn": b"fake-person-rknn",
        "fire_smoke_yolo11n.rv1126b.int8.rknn": b"fake-fs-rknn",
        "yolo8n_rawhead_int8.rknn": b"fake-coco-rknn",
    }
    patched_catalog = {}
    for fname, body in files.items():
        target = (shared_dir / f"blob-{fname}") if fname.startswith("fire_") else (models_dir / fname)
        target.write_bytes(body)
        if fname.startswith("fire_"):
            (models_dir / fname).symlink_to(target)
        patched_catalog[fname] = {
            "classes": config_checks.MODEL_CATALOG[fname]["classes"],
            "sha256": hashlib.sha256(body).hexdigest(),
        }
    outside = tmp_path / "evil.rknn"
    outside.write_bytes(b"evil")
    (models_dir / "escape.rknn").symlink_to(outside)

    # First verify real pinned catalog digest rejects tampered bytes BEFORE _load_model runs.
    loads = []
    app_tamper = VisionGenericApp()
    app_tamper._manifest = {"models": []}
    app_tamper._bind_class_names([], str(app_dir))
    app_tamper._load_model = lambda p: loads.append(p) or SimpleNamespace(infer=lambda x: [], release=lambda: None)
    with pytest.raises(ConfigError, match="model_sha256 mismatch"):
        app_tamper.setup({"profile": "fire_smoke_v1", "preview_port": 0})
    assert loads == []

    monkeypatch.setattr(config_checks, "MODEL_CATALOG", patched_catalog)

    def _new_app():
        a = VisionGenericApp()
        a._manifest = {"models": []}
        a._bind_class_names([], str(app_dir))
        a._load_model = lambda p: loads.append(p) or SimpleNamespace(infer=lambda x: [], release=lambda: None)
        return a

    # M2: invalid native line_cross / slot_coverage config fails BEFORE _load_model runs!
    from vb_algo_ctypes import VbAlgoError
    for bad_prof, bad_an in (
        ("parking_counting_v1", '[{"name":"line_cross","config":{}}]'),
        ("parking_slots_v1", '[{"name":"slot_coverage","config":{}}]'),
    ):
        loads.clear()
        with pytest.raises(VbAlgoError):
            _new_app().setup({"profile": bad_prof, "analyzers_json": bad_an})
        assert loads == []

    # Happy paths: all 4 profiles select their compatible model from manifest models=[].
    lc_an = json.dumps([{"name": "line_cross", "config": {"lines": [{"id": "g", "a": [0.0, 0.5], "b": [1.0, 0.5]}]}}])
    sl_an = json.dumps([{"name": "slot_coverage", "config": {"slots": [{"id": "s1", "polygon": [[0.1, 0.1], [0.4, 0.1], [0.4, 0.5], [0.1, 0.5]]}]}}])
    for prof_cfg, expect_name, expect_frame in (
        ({"profile": "edge_security_v1", "preview_port": 0}, "yolov8n_zoo_int8.rv1126b.rknn", "hw"),
        ({"profile": "fire_smoke_v1", "preview_port": 0}, "blob-fire_smoke_yolo11n.rv1126b.int8.rknn", "hw-direct"),
        ({"profile": "parking_counting_v1", "site_id": "lot-1", "stream_id": "g1", "preview_port": 0, "analyzers_json": lc_an}, "yolo8n_rawhead_int8.rknn", "hw-direct"),
        ({"profile": "parking_slots_v1", "site_id": "lot-1", "stream_id": "b1", "preview_port": 0, "analyzers_json": sl_an}, "yolo8n_rawhead_int8.rknn", "hw-direct"),
    ):
        loads.clear()
        a = _new_app()
        a.setup(prof_cfg)
        try:
            assert len(loads) == 1 and Path(loads[0]).name == expect_name
            assert a.model_frame == expect_frame
            assert a._apply_validated_reload({"confidence": 0.5}) is True and a.confidence == 0.5
            # Restart-only changes must fail reload.
            assert a._apply_validated_reload({"model_path": "models/yolo8n_rawhead_int8.rknn"}) is False
            if prof_cfg["profile"].startswith("parking_"):
                assert a._apply_validated_reload({"site_id": "other-lot"}) is False
                assert a._apply_validated_reload({"capacity": 99}) is False
        finally:
            a.finish()

    # Incompatible models, path traversal, symlink escape, SHA conflict, and unknown models fail closed before _load_model.
    for bad_cfg, pat in (
        ({"profile": "fire_smoke_v1", "model_path": "models/yolov8n_zoo_int8.rv1126b.rknn"}, "fire/smoke model"),
        ({"profile": "edge_security_v1", "model_path": "models/fire_smoke_yolo11n.rv1126b.int8.rknn"}, "person"),
        ({"profile": "parking_counting_v1", "model_path": "models/yolov8n_zoo_int8.rv1126b.rknn", "analyzers_json": lc_an}, "COCO vehicle"),
        ({"profile": "parking_slots_v1", "model_path": "models/fire_smoke_yolo11n.rv1126b.int8.rknn", "analyzers_json": sl_an}, "COCO vehicle"),
        ({"profile": "edge_security_v1", "model_path": "../evil.rknn"}, "traversal"),
        ({"profile": "edge_security_v1", "model_path": "models/escape.rknn"}, "escapes"),
        ({"profile": "edge_security_v1", "model_path": str(outside)}, "escapes"),
        ({"profile": "fire_smoke_v1", "model_sha256": "a" * 64}, "conflicts with catalog digest"),
    ):
        loads.clear()
        a = _new_app()
        with pytest.raises(ConfigError, match=pat):
            a.setup(bad_cfg)
        assert loads == []

    # Custom non-catalog model inside app_dir fails without labels_json, succeeds with labels_json.
    custom = models_dir / "custom_fs.rknn"
    custom.write_bytes(b"custom-fs")
    loads.clear()
    a_no_lbl = _new_app()
    with pytest.raises(ConfigError, match="unknown model"):
        a_no_lbl.setup({"profile": "fire_smoke_v1", "model_path": "models/custom_fs.rknn"})
    assert loads == []
    a_lbl = _new_app()
    a_lbl.setup({"profile": "fire_smoke_v1", "model_path": "models/custom_fs.rknn", "labels_json": '{"0":"smoke","1":"fire"}'})
    try:
        assert loads == [str(custom.resolve())]
    finally:
        a_lbl.finish()

    # Conflict between flat model_path and vb_config_json backend.model_path is rejected before _load_model.
    vb_ov = {
        "schema": "vb.config/1", "device_id": "d1",
        "backend": {"name": "recamera_pro", "model_path": "models/yolov8n_zoo_int8.rv1126b.rknn"},
        "mqtt": {"host": "", "port": 1883, "topic_root": "sensecraft/security/d1"},
        "streams": [{"stream_id": "cam-0", "url": "recamera://frame.sock", "options": {"analyzers": []}}],
        "app": {"module": "x:Y", "options": {"labels": {"0": "person"}, "output": {"profile": "edge_security_v1"}}},
    }
    # R6-M2: preloaded branch rejects distinct canonical files that share the same basename.
    from kit.app import ModelRegistry, _ModelHandle
    other_dir = models_dir / "other"
    other_dir.mkdir()
    dup_person = other_dir / "yolov8n_zoo_int8.rv1126b.rknn"
    dup_person.write_bytes(b"fake-person-other")
    a_dup = VisionGenericApp()
    a_dup._manifest = {"models": []}
    a_dup._bind_class_names([], str(app_dir))
    reg_dup = ModelRegistry()
    reg_dup._register("model", _ModelHandle("model", str(models_dir / "yolov8n_zoo_int8.rv1126b.rknn"), a_dup, SimpleNamespace(infer=lambda x: [], release=lambda: None)), ("first",))
    a_dup.models = reg_dup
    with pytest.raises(ConfigError, match="conflicts with preloaded model"):
        a_dup.setup({"model_path": "models/other/yolov8n_zoo_int8.rv1126b.rknn", "vb_config_json": json.dumps(vb_ov)})
    # R6-m1: symlink alias pointing to the same canonical target passes validation cleanly.
    alias_person = models_dir / "alias.rknn"
    alias_person.symlink_to(models_dir / "yolov8n_zoo_int8.rv1126b.rknn")
    loads.clear()
    a_alias = _new_app()
    a_alias.setup({"model_path": "models/alias.rknn", "vb_config_json": json.dumps(vb_ov)})
    try:
        assert len(loads) == 1
    finally:
        a_alias.finish()
    # R5-m1: equivalent canonical paths (./models/... vs models/...) are accepted without false conflict.
    loads.clear()
    a_eq = _new_app()
    a_eq.setup({"model_path": "./models/yolov8n_zoo_int8.rv1126b.rknn", "vb_config_json": json.dumps(vb_ov)})
    try:
        assert len(loads) == 1
    finally:
        a_eq.finish()
    loads.clear()
    a_conf = _new_app()
    with pytest.raises(ConfigError, match="conflicts"):
        a_conf.setup({"model_path": "models/yolo8n_rawhead_int8.rknn", "vb_config_json": json.dumps(vb_ov)})
    assert loads == []
