"""登记过的模型：说明、切换、两个端点与「先推理再就绪」。"""
import json
import sys
import time
import types
import urllib.request
from pathlib import Path

import numpy as np
import pytest

APP_DIR = Path(__file__).parents[1]
REPO_DIR = APP_DIR.parents[1]
ONNX = "a" * 64


@pytest.fixture
def app_module(monkeypatch):
    for name in ("rtsp_source", "device_model", "app"):
        monkeypatch.delitem(sys.modules, name, raising=False)
    for path in (REPO_DIR, REPO_DIR / "market", APP_DIR):
        monkeypatch.syspath_prepend(str(path))
    import app
    yield app
    for name in ("rtsp_source", "device_model", "app"):
        sys.modules.pop(name, None)


def metadata(**changes):
    doc = {
        "schema_version": 1, "platform": "rv1126b", "format": "rknn",
        "task": "object-detection", "model_id": "line/v2", "labels": ["scratch", "dent"],
        "input": {"name": "images", "shape": [1, 320, 320, 3], "dtype": "uint8",
                  "layout": "NHWC", "color_format": "RGB", "normalization": "baked"},
        "outputs": [{"name": "output", "shape": [1, 2100, 7], "dtype": "float32",
                     "layout": "BNC", "role": "detections"}],
        "postprocess": {"kind": "yolo-decoded", "box_format": "xywh",
                        "objectness": True, "scores": "probabilities"},
        "onnx_sha256": ONNX,
    }
    doc.update(changes)
    return doc


class FakeRknn:
    """每次推理都报一个框：像素坐标 (80, 40, 32, 16)，类别 1。"""

    inputs: list = []
    channels = 7
    bad_value = None        # in one place of the output

    def load_rknn(self, path):
        return 0 if Path(path).read_bytes().startswith(b"RKNN") else -1

    def init_runtime(self, **_):
        return 0

    def inference(self, inputs, data_format):
        FakeRknn.inputs.append(inputs[0])
        out = np.zeros((1, 2100, self.channels), np.float32)
        out[0, 0] = [80, 40, 32, 16, 0.9, 0.1, 1.0][:self.channels]
        if self.bad_value is not None:
            out[0, 700, 2] = self.bad_value
        return [out]

    def release(self):
        pass


@pytest.fixture
def camera(app_module, tmp_path, monkeypatch):
    """真的登记一个模型，NPU 用假的。"""
    from appmgr import paths, workflow_model_contract as contract
    monkeypatch.setattr(paths, "APPMGR_DIR", str(tmp_path / "appmgr"))
    FakeRknn.inputs = []
    FakeRknn.channels = 7
    FakeRknn.bad_value = None
    api = types.ModuleType("rknnlite.api")
    api.RKNNLite = FakeRknn
    monkeypatch.setitem(sys.modules, "rknnlite", types.ModuleType("rknnlite"))
    monkeypatch.setitem(sys.modules, "rknnlite.api", api)

    def register(data=b"RKNN-model", **changes):
        import hashlib
        doc = contract.metadata(metadata(**changes))
        sha = hashlib.sha256(data).hexdigest()
        folder = contract.root() / app_module.APP_ID / "assets" / sha / doc["model_id"]
        folder.mkdir(parents=True)
        for parent in (folder, *folder.parents):
            if tmp_path in parent.parents:
                parent.chmod(0o755)
        (folder / "model.rknn").write_bytes(data)
        contract.atomic_json(folder / "model.json", {**doc, "sha256": sha})
        contract.atomic_json(contract.root() / app_module.APP_ID / "bindings.json",
                             [{"model_id": doc["model_id"], "sha256": sha}])
        return sha
    return register


def make_app(app_module, **config):
    app = app_module.QualityInspectionApp()
    app._manifest = json.loads((APP_DIR / "manifest.json").read_text(encoding="utf-8"))
    app._bind_params({"modbus_enabled": False, "stream_url": "rtsp://127.0.0.1:1/x", **config})
    return app


def test_bundled_model_is_used_without_an_id(app_module, tmp_path):
    if not app_module.CLASSES:
        pytest.skip("this app has no bundled model")
    path = tmp_path / "own.rknn"
    path.write_bytes(b"RKNN")
    config = make_app(app_module, model_path=str(path)).build_config()
    assert config["model"]["path"] == str(path)
    assert config["classes"] == list(app_module.CLASSES)
    assert config["model"]["input_size"] == [640, 640]


def test_registered_model_brings_its_classes_and_size(app_module, camera):
    camera()
    app = make_app(app_module, model_id="line/v2")
    config = app.build_config()
    assert config["classes"] == ["scratch", "dent"]
    assert config["model"]["input_size"] == [320, 320]
    assert config["model"]["onnx_sha256"] == ONNX


@pytest.mark.parametrize("changes, message", [
    ({"onnx_sha256": ""}, "onnx_sha256"),
    ({"postprocess": {"kind": "yolo-decoded", "box_format": "xywh", "objectness": True,
                      "scores": "logits"}}, "output format"),
    ({"outputs": [{"name": "detections", "shape": [1, 7, 2100], "dtype": "float32",
                   "layout": "BCN", "role": "detections"}]}, "output format"),
])
def test_a_description_from_elsewhere_is_refused(app_module, camera, changes, message):
    from device_model import ModelError
    camera(**changes)
    with pytest.raises(ModelError, match=message):
        make_app(app_module, model_id="line/v2").build_config()


def test_unknown_id_does_not_fall_back_to_the_bundled_model(app_module, camera):
    from device_model import ModelError
    camera()
    with pytest.raises(ModelError, match="line/v9"):
        make_app(app_module, model_id="line/v9").build_config()


def test_ready_only_after_an_inference_and_endpoints_name_the_model(app_module, camera):
    import socket
    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        port = probe.getsockname()[1]
    sha = camera()
    app = make_app(app_module, model_id="line/v2", port=port)
    assert app.app_center_runtime()["deployment"]["status"] == "starting"
    app.prepare_runtime()
    assert len(FakeRknn.inputs) == 1 and FakeRknn.inputs[0].shape == (1, 320, 320, 3)

    app._service.web.start()
    try:
        def get(path):
            with urllib.request.urlopen(f"http://127.0.0.1:{port}{path}", timeout=5) as r:
                return json.load(r)
        assert get("/app-center/models")["validation"] == {
            "line/v2": {"status": "ready", "sha256": sha, "error": None}}
        runtime = get("/app-center/workflow-runtime?include_result=false")
        assert runtime["deployment"]["status"] == "running"
        assert runtime["inspection"]["model_id"] == "line/v2"
        assert runtime["inspection"]["model_sha256"] == sha
        assert runtime["inspection"]["frames_processed"] == 0
        assert runtime["inspection"]["inferences"] == 0
        assert runtime["inspection"]["sources"][0]["error"] is None
        app._service.picture_problem = "picture unusable: dark"
        assert "unusable" in get("/app-center/workflow-runtime")["inspection"]["sources"][0]["error"]
        preview = runtime["preview"]
        url = (f"http://127.0.0.1:{port}/app-center/workflow-preview?pipeline_id="
               f"{preview['pipeline_id']}&output={preview['outputs'][0]['id']}")
        with urllib.request.urlopen(url, timeout=5) as response:
            assert response.headers["Content-Type"] == "image/jpeg"
            assert response.read().startswith(b"\xff\xd8\xff")
    finally:
        app._service.web.stop()


def test_registered_model_gets_rgb_and_its_boxes_are_not_decoded_again(app_module, camera):
    camera()
    app = make_app(app_module, model_id="line/v2")
    app.prepare_runtime()
    frame = np.zeros((320, 320, 3), np.uint8)
    frame[..., 0] = 200                                    # BGR: blue
    [found] = app._service.detector.detect(frame)
    assert FakeRknn.inputs[-1][0, 0, 0].tolist() == [0, 0, 200]
    assert found.class_name == "dent"
    assert [found.cx, found.cy, found.w, found.h] == pytest.approx(
        [80 / 320, 40 / 320, 32 / 320, 16 / 320])


@pytest.mark.parametrize("break_it", ["file", "output", "nan", "inf", "changed later"])
def test_a_broken_model_fails_before_ready(app_module, camera, tmp_path, break_it):
    camera(data=b"JUNK" if break_it == "file" else b"RKNN-model")
    if break_it == "output":
        FakeRknn.channels = 6
    elif break_it in ("nan", "inf"):
        FakeRknn.bad_value = float(break_it)
    elif break_it == "changed later":
        [stored] = tmp_path.rglob("model.rknn")
        stored.write_bytes(b"RKNN-other")
    with pytest.raises(SystemExit) as stop:
        make_app(app_module, model_id="line/v2").prepare_runtime()
    assert_says_how_to_recover(str(stop.value), "line/v2")


def assert_says_how_to_recover(message, model_id):
    manifest = json.loads((APP_DIR / "manifest.json").read_text(encoding="utf-8"))
    [(group, field)] = [(group, item) for group in manifest["config_schema"]["groups"]
                        for item in group["items"] if item["key"] == "model_id"]
    for text in (model_id, group["title"], group["title_zh"], field["title"], field["title_zh"]):
        assert text in message
    assert len(message.encode()) < 1500       # appmgr keeps only the end of the log


def test_a_missing_model_also_says_how_to_recover(app_module, camera):
    camera()
    with pytest.raises(SystemExit) as stop:
        make_app(app_module, model_id="line/v9").prepare_runtime()
    assert_says_how_to_recover(str(stop.value), "line/v9")


def test_other_faults_do_not_blame_the_selected_model(app_module, camera):
    camera()
    app = make_app(app_module, model_id="line/v2")
    app.assembly_file = "/nowhere.json"
    with pytest.raises(SystemExit) as stop:
        app.prepare_runtime()
    assert "/nowhere.json" in str(stop.value) and "line/v2" not in str(stop.value)


def test_messages_carry_the_type_of_the_app(app_module, camera, monkeypatch):
    camera()
    app = make_app(app_module, model_id="line/v2", min_score=0.5)
    app.prepare_runtime()
    sent = []
    monkeypatch.setattr(app._service.publisher, "publish", sent.append)
    source = app._service.sources[0]
    picture = np.tri(64, dtype=np.uint8)[..., None].repeat(3, 2) * 255
    source._queue.put((picture, types.SimpleNamespace(
        stream_id=source.spec.stream_id, frame_id=1, width=64, height=64,
        capture_ns=time.monotonic_ns())))
    assert app._service.process_once(source)
    assert [(e["type"], e["verdict"]) for e in sent] == [({
        "inspection-assembly": "assembly_inspection_result",
        "inspection-surface": "surface_inspection_result"}[app_module.APP_ID], "NG")]


@pytest.mark.parametrize("problem, text", [
    ("in use", ("端口正被另一个应用使用，PLC 读到的不是本应用的结果", "is in use by another app")),
    ("not available", ("端口暂时打不开，PLC 读不到本应用的结果", "cannot be opened"))])
def test_runtime_says_when_the_plc_does_not_read_this_app(app_module, camera, monkeypatch,
                                                          problem, text):
    camera()
    app = make_app(app_module, model_id="line/v2")
    app.prepare_runtime()
    deployment = app.app_center_runtime()["deployment"]
    assert "error" not in deployment and deployment["workflow_id"] == "line/v2: scratch, dent"
    modbus = app._service.modbus
    monkeypatch.setattr(modbus, "problem", problem)
    message = app.app_center_runtime()["deployment"]["error"]["message"]
    assert f"{modbus.port} {text[0]}" in message and f"Port {modbus.port} {text[1]}" in message
    assert message.startswith(f"Port {modbus.port} {problem}, not on the PLC.")
    assert "{" not in message
    assert app._service.result_preview._port() == (modbus.port, problem)
    assert app._service.health()["status"] == "degraded"
    assert app._service.result_preview._model == ("line/v2", ("scratch", "dent"))


@pytest.fixture
def without_model(app_module, monkeypatch):
    monkeypatch.setattr(app_module, "CLASSES", ())
    monkeypatch.setattr(app_module, "DEFAULT_MODEL_PATH", "")
    monkeypatch.setattr(app_module.resolve_model_path, "__kwdefaults__",
                        {"bundled_path": "", "legacy_path": ""})
    return app_module


def test_without_a_model_the_app_starts_but_never_judges(without_model, monkeypatch):
    app = make_app(without_model, modbus_enabled=True, modbus_port=0)
    app.prepare_runtime()
    service = app._service
    sent = []
    monkeypatch.setattr(service.publisher, "publish", sent.append)
    service.modbus.start()
    try:
        source = service.sources[0]
        picture = np.tri(64, dtype=np.uint8)[..., None].repeat(3, 2) * 255      # usable
        source._queue.put((picture, types.SimpleNamespace(
            stream_id=source.spec.stream_id, frame_id=1, width=64, height=64,
            capture_ns=time.monotonic_ns())))
        assert service.process_once(source)
        assert service.modbus.store.read_coils() == [0, 0]
    finally:
        service.modbus.stop()
    health = service.health()
    assert health["inferences"] == 0 and health["status"] == "degraded" and sent == []
    told = app.app_center_runtime()["inspection"]["sources"][0]["error"]
    assert told == "no model, see app card"     # longer text is cut off in the picture
    assert service.result_preview._latest[3].verdict == "PENDING"
    assert app.app_center_models() == {"validation": {}}
    assert app.app_center_runtime()["deployment"]["workflow_id"] == "没有选择模型 no model"


def test_the_placeholder_never_judges(app_module, camera):
    if app_module.CLASSES:
        pytest.skip("this app has a bundled model")
    path = APP_DIR / app_module.MANIFEST["artifacts"][0]["file"]
    app = make_app(app_module)
    for value in (app.model_path, str(path), path.name):
        app.model_path = value
        assert app.select_model() is app_module.NO_MODEL
    camera(data=path.read_bytes())          # a user uploads it as a model
    with pytest.raises(SystemExit, match="placeholder of the app, not a model"):
        make_app(app_module, model_id="line/v2").prepare_runtime()
    assert FakeRknn.inputs == []


def test_a_broken_model_leads_back_to_no_model(without_model, camera):
    camera(data=b"JUNK")
    with pytest.raises(SystemExit) as stop:
        make_app(without_model, model_id="line/v2").prepare_runtime()
    assert_says_how_to_recover(str(stop.value), "line/v2")
    assert "bundled" not in str(stop.value) and "随包" not in str(stop.value)


def test_manifest_lets_the_console_save_settings(app_module):
    manifest = json.loads((APP_DIR / "manifest.json").read_text(encoding="utf-8"))
    from appmgr import config, workflow_ui
    assert workflow_ui.supported(manifest)
    values = config.schema_defaults(manifest)
    assert json.loads(values["workflow_parameters"]) == {}   # firmware V1.3.4 parses it
    assert values["port"] >= 1024 and values["model_id"] == ""
