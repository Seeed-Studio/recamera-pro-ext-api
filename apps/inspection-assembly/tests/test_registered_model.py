"""登记过的模型：说明、切换、两个端点与「先推理再就绪」。"""
import json
import os
import sys
import threading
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
        rows = 21 * inputs[0].shape[1] ** 2 // 1024
        out = np.zeros((1, rows, self.channels), np.float32)
        box = [80, 40, 32, 16, 0.9, 0.1, 1.0][:self.channels]
        out[0, 0, :len(box)] = box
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
    app = app_module.InspectionAssemblyApp()
    app._manifest = json.loads((APP_DIR / "manifest.json").read_text(encoding="utf-8"))
    app._bind_params({"modbus_enabled": False, "stream_url": "rtsp://127.0.0.1:1/x", **config})
    return app


def test_demo_model_is_used_only_when_it_is_chosen(app_module, upgraded):
    app = make_app(app_module, model_id=app_module.DEMO_ID)
    model = app.select_model()
    assert (model.path, model.classes) == (app_module.DEFAULT_MODEL_PATH, app_module.CLASSES)
    assert model.model_id == app_module.DEMO_ID and not model.decoded
    # The setting of earlier versions never decides.
    for empty in ({}, {"model_id": ""}, {"model_id": "  "}, {"model_path": "/own.rknn"}):
        assert make_app(app_module, **empty).select_model() is app_module.NO_MODEL
    default = json.loads((APP_DIR / "manifest.json").read_text())["config_schema"]["groups"]
    assert [i["default"] for g in default for i in g["items"] if i["key"] == "model_id"] == [""]


@pytest.fixture
def upgraded(app_module, tmp_path, monkeypatch):
    """A camera on which the App Center has just installed this version over `previous`."""
    from appmgr import config, paths
    monkeypatch.setattr(paths, "venv_dir", lambda app: str(tmp_path / "venvs" / app))
    monkeypatch.setattr(paths, "appdata_dir", lambda app: str(tmp_path / "appdata" / app))
    monkeypatch.setattr(paths, "app_dir", lambda app: str(tmp_path / "apps" / app))
    monkeypatch.setattr(paths, "APPMGR_DIR", str(tmp_path / "appmgr"))
    api = types.ModuleType("rknnlite.api")
    api.RKNNLite = FakeRknn
    FakeRknn.channels, FakeRknn.bad_value, FakeRknn.inputs = 11, None, []
    monkeypatch.setitem(sys.modules, "rknnlite", types.ModuleType("rknnlite"))
    monkeypatch.setitem(sys.modules, "rknnlite.api", api)
    bundled = tmp_path / "bundled.rknn"
    bundled.write_bytes(b"RKNN")
    monkeypatch.setattr(app_module, "DEFAULT_MODEL_PATH", str(bundled))
    record = tmp_path / "venvs" / app_module.APP_ID / "rollback.json"
    installs = iter(range(1, 99))

    class Camera:
        def install(self, previous):
            record.parent.mkdir(parents=True, exist_ok=True)
            record.write_text(json.dumps({"previous_release_id": previous}))
            os.utime(record, ns=(0, next(installs)))

        def save(self, **values):
            config.write_user_config(app_module.APP_ID, values)

        def saved(self):
            return config.load_user_config(app_module.APP_ID)

        def start(self, settled=True, judged=1):
            """What the App Center does: defaults, then the saved settings. `settled`: the app
            then runs for a while."""
            app = self.app = make_app(app_module, **self.saved())
            app.prepare_runtime()
            stopped = threading.Event()
            if settled and app._kept_choice:
                monkeypatch.setattr(app_module, "SAVE_CHOICE_AFTER_S", 0.01)
                threading.Timer(0.2, stopped.set).start()
                app._save_choice_later(types.SimpleNamespace(inferences=judged), stopped)
            return app._model.model_id

    return Camera()


@pytest.mark.parametrize("previous", ["0.1.1-a1", "0.1.4-0123456789abcdef", "0.1.6-x", "0.1.7-y"])
@pytest.mark.parametrize("saved", [{}, {"min_score": 0.5, "stream_id": "line1"}, {"model_path": ""},
                                   {"model_id": ""}])
def test_upgrade_goes_on_with_the_model_used_before(upgraded, app_module, previous, saved):
    upgraded.save(**saved)
    upgraded.install(previous)
    assert upgraded.start() == app_module.DEMO_ID
    assert upgraded.saved() == {**saved, "model_id": app_module.DEMO_ID}     # shown in the settings
    assert upgraded.start() == app_module.DEMO_ID


def test_old_default_path_means_the_bundled_model(upgraded, app_module):
    upgraded.save(model_path=app_module.LEGACY_MODEL_PATH)
    upgraded.install("0.1.4-a")
    assert upgraded.start() == app_module.DEMO_ID


def test_upgrade_keeps_a_pushed_model(upgraded, app_module, camera):
    camera()
    FakeRknn.channels = 7
    upgraded.save(model_id="line/v2")
    upgraded.install("0.1.7-a")
    assert upgraded.start() == "line/v2" == upgraded.start()
    assert upgraded.saved() == {"model_id": "line/v2"}
    upgraded.save(model_id="")              # cleared later: nothing comes back
    assert upgraded.start() == "" == upgraded.start()


@pytest.mark.parametrize("other", ["pcb-demo", None])
def test_own_file_is_kept_until_another_choice_and_never_comes_back(upgraded, tmp_path, other):
    own = tmp_path / "own.rknn"
    own.write_bytes(b"RKNN")
    upgraded.save(model_path=str(own))
    upgraded.install("0.1.4-a")
    assert upgraded.start() == str(own) == upgraded.saved()["model_id"]
    assert upgraded.app.build_config()["model"]["path"] == str(own)
    assert upgraded.app.app_center_models() == {"validation": {}}
    assert upgraded.app.model_label() == "own.rknn"
    if other:
        upgraded.save(model_id=other)
        assert upgraded.start() == other
    upgraded.save(model_id="")
    FakeRknn.inputs = []
    assert upgraded.start() == "" == upgraded.start() and FakeRknn.inputs == []


@pytest.mark.parametrize("cleared", ["", None])
def test_clearing_the_model_after_an_upgrade_is_final(upgraded, app_module, cleared):
    upgraded.install("0.1.4-a")
    assert upgraded.start() == app_module.DEMO_ID
    upgraded.save(model_id=cleared)
    assert upgraded.start() == "" == upgraded.start()
    upgraded.install("0.1.8-b")                     # the next update does not bring it back
    assert upgraded.start() == ""


@pytest.mark.parametrize("saved", [{}, {"stream_id": "line1"}, {"model_path": "own.rknn"}])
@pytest.mark.parametrize("fault", ["model", "later"])
def test_failed_upgrade_leaves_settings_that_0_1_7_understands(upgraded, app_module, tmp_path,
                                                               saved, fault):
    """The App Center goes back to 0.1.7 and keeps every setting saved in between. 0.1.7 uses the
    bundled model while `model_id` is empty, and does not start with an ID it does not know."""
    from appmgr import config
    if "model_path" in saved:
        own = tmp_path / saved["model_path"]
        own.write_bytes(b"RKNN")
        saved = {"model_path": str(own)}
    upgraded.save(**saved)
    before = config.snapshot_upgrade_config(app_module.APP_ID)
    upgraded.install("0.1.7-a")
    if fault == "model":
        FakeRknn.bad_value = float("nan")
        with pytest.raises(SystemExit):
            upgraded.start()
        FakeRknn.bad_value = None
    else:                                           # ready, but then the port is in use, for example
        upgraded.start(settled=False)
    assert upgraded.saved() == saved
    config.restore_upgrade_config(before)
    assert upgraded.saved() == saved and not upgraded.saved().get("model_id")
    upgraded.save(model_path="")
    upgraded.install("0.1.7-a")                     # the second attempt keeps the model again
    assert upgraded.start() == app_module.DEMO_ID


def test_going_back_to_0_1_7_and_updating_again_keeps_its_model(upgraded, app_module):
    upgraded.install("0.1.4-a")
    assert upgraded.start() == app_module.DEMO_ID
    upgraded.save(model_id="")                      # as the README says; 0.1.7 then uses its own
    upgraded.install("0.1.7-a")
    assert upgraded.start() == app_module.DEMO_ID


def test_choice_is_saved_only_after_real_pictures_were_judged(upgraded, app_module):
    upgraded.install("0.1.4-a")
    assert upgraded.start(judged=0) == app_module.DEMO_ID and "model_id" not in upgraded.saved()


def test_choice_waits_longer_than_the_app_center_can_go_back(app_module):
    health = json.loads((APP_DIR / "manifest.json").read_text())["health"]
    assert app_module.SAVE_CHOICE_AFTER_S >= 2 * health["stabilization_sec"] + 5


@pytest.mark.parametrize("broken", ["_mark", "write"])
def test_half_written_choice_never_restores_a_cleared_model(upgraded, app_module, monkeypatch,
                                                            broken):
    from appmgr import config

    def fail(*_):
        raise OSError("disk full")

    upgraded.install("0.1.4-a")
    with monkeypatch.context() as patch:
        patch.setattr(*((app_module, "_mark") if broken == "_mark"
                        else (config, "write_user_config")), fail)
        assert upgraded.start() == app_module.DEMO_ID
    if broken == "_mark":
        assert "model_id" not in upgraded.saved()           # nothing yet, tried again
        assert upgraded.start() == app_module.DEMO_ID == upgraded.saved()["model_id"]
        upgraded.save(model_id="")
    assert upgraded.start() == "" == upgraded.start()


def test_a_model_chosen_meanwhile_is_not_overwritten(upgraded, app_module):
    upgraded.install("0.1.4-a")
    upgraded.start(settled=False)
    upgraded.save(model_id="line/v2")
    app_module.save_choice(app_module.DEMO_ID)
    assert upgraded.saved()["model_id"] == "line/v2"


def test_an_added_model_cannot_take_the_name_of_the_demo(upgraded, app_module, camera):
    camera(model_id=app_module.DEMO_ID)
    FakeRknn.inputs = []
    upgraded.save(model_id=app_module.DEMO_ID)
    with pytest.raises(SystemExit, match="is the name of the built-in demo") as stop:
        upgraded.start()
    assert "内置演示模型的名称" in str(stop.value) and FakeRknn.inputs == []


@pytest.mark.parametrize("previous", [None, "0.1.8-a", "0.1.10-a", "0.2.0-a", "garbage"])
def test_new_installation_has_no_model_even_with_saved_settings(upgraded, previous):
    upgraded.save(stream_id="line1", min_score=0.5)      # the desktop app saves these first
    upgraded.install(previous)
    assert upgraded.start() == "" and "model_id" not in upgraded.saved()
    assert FakeRknn.inputs == []


def test_an_unreadable_record_means_no_model(upgraded, app_module, tmp_path):
    upgraded.install("0.1.4-a")
    (tmp_path / "venvs" / app_module.APP_ID / "rollback.json").write_text("{")
    assert upgraded.start() == ""


def test_without_a_record_there_is_no_model(upgraded):
    assert upgraded.start() == ""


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
    with pytest.raises(SystemExit) as stop:
        make_app(app_module, model_id="line/v2", assembly_file="/nowhere.json").prepare_runtime()
    assert "/nowhere.json" in str(stop.value) and "line/v2" not in str(stop.value)


def test_without_a_model_the_app_starts_but_never_judges(upgraded, app_module, monkeypatch):
    upgraded.start()
    app = make_app(app_module, modbus_enabled=True)
    monkeypatch.setattr(app, "modbus_port", 0)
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
    runtime = app.app_center_runtime()
    # Longer text is cut off in the picture.
    assert runtime["inspection"]["sources"][0]["error"] == "no model, see app card"
    assert runtime["deployment"]["workflow_id"] == "没有选择模型 no model"
    assert service.result_preview._latest[3].verdict == "PENDING"
    assert app.app_center_models() == {"validation": {}}


def test_card_and_results_name_the_model_and_its_classes(app_module, camera):
    camera()
    app = make_app(app_module, model_id="line/v2")
    app.prepare_runtime()
    assert app.app_center_runtime()["deployment"]["workflow_id"] == "line/v2: scratch, dent"
    assert app._service.result_preview._model == ("line/v2", ("scratch", "dent"))


def test_manifest_lets_the_console_save_settings(app_module):
    manifest = json.loads((APP_DIR / "manifest.json").read_text(encoding="utf-8"))
    from appmgr import config, workflow_ui
    assert workflow_ui.supported(manifest)
    values = config.schema_defaults(manifest)
    assert json.loads(values["workflow_parameters"]) == {}   # firmware V1.3.4 parses it
    assert values["port"] >= 1024 and values["model_id"] == ""
