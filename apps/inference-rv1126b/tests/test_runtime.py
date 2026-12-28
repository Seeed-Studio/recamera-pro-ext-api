import importlib.util
import json
import os
import socket
import sys
import types
import urllib.error
import urllib.request
from pathlib import Path

import pytest

pytestmark = pytest.mark.skipif(
    not os.environ.get("INFERENCE_ENGINE_ROOT"),
    reason="Set INFERENCE_ENGINE_ROOT to the pinned engine checkout",
)

APP_DIR = Path(__file__).resolve().parents[1]
SDK_ROOT = APP_DIR.parents[1]
ENGINE_ROOT = Path(os.environ.get("INFERENCE_ENGINE_ROOT", "/__unconfigured_engine__"))


@pytest.fixture
def wrapper(monkeypatch, tmp_path, startup):
    monkeypatch.syspath_prepend(str(APP_DIR / "tests"))
    from fake_camera import Camera
    from inference.edge import video

    monkeypatch.setattr(video, "open_camera", Camera)
    monkeypatch.setitem(sys.modules, "appmgr", types.ModuleType("appmgr"))
    monkeypatch.setitem(sys.modules, "appmgr.workflow_download", types.ModuleType("appmgr.workflow_download"))
    monkeypatch.setitem(sys.modules, "appmgr.workflow_model_contract", types.SimpleNamespace(bindings=lambda *a, **k: []))

    class App:
        def setup(self, config):
            self.config = config
            self._stop_flag = False

        def finish(self):
            self.finished = True

    monkeypatch.setitem(
        sys.modules,
        "kit.app",
        types.SimpleNamespace(
            App=App, run_app=lambda app: None, open_result_sink=lambda *a, **kw: None
        ),
    )
    monkeypatch.setitem(
        sys.modules,
        "kit.config",
        types.SimpleNamespace(appdata_root=lambda: str(tmp_path / "appdata"), app_dir_of=lambda app: str(APP_DIR)),
    )
    with socket.socket() as reservation:
        reservation.bind(("127.0.0.1", 0))
        port = reservation.getsockname()[1]
    monkeypatch.setenv("INFERENCE_EDGE_PORT", str(port))
    path = APP_DIR / "app.py"
    spec = importlib.util.spec_from_file_location("edge_deployment_test", path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    app = module.InferenceEdgeApp()
    try:
        yield app, {"host": "127.0.0.1", "port": port}
    finally:
        app.finish()
        if getattr(app, "_http_thread", None):
            assert not app._http_thread.is_alive()
        assert app.finished


def test_runtime_serves_results_models_and_health_without_editors(wrapper, deployment, startup, monkeypatch):
    app, local = wrapper
    monkeypatch.setattr(startup, "_download", lambda config: pytest.fail("duplicate download"))
    app.setup({**local, **deployment[0]})
    app.prepare_runtime()
    base = f"http://127.0.0.1:{local['port']}"

    def request(path, method="GET"):
        req = urllib.request.Request(base + path, method=method)
        return urllib.request.urlopen(req, timeout=10)

    with request("/healthz") as response:
        assert json.load(response)["profile"] == "rv1126b"
    with request("/app-center/workflow-runtime?include_result=true") as response:
        runtime = json.load(response)
        assert runtime["deployment"]["workflow_id"] == "rf_cloud_active"
        assert runtime["latest"] and runtime["video"]["frames"] > 0
    for path in ("/device", "/ui/assets/device.js", "/app-center/models", "/build/api/models"):
        with request(path) as response:
            assert response.status == 200
    for path in ("/", "/ui/", "/build", "/build/", "/legacy", "/build/edit/test",
                 "/ui/assets/index.html", "/ui/assets/build.html", "/ui/assets/app.js",
                 "/ui/assets/builder.js", "/ui/session", "/build/api", "/build/api/rf_cloud_active"):
        with pytest.raises(urllib.error.HTTPError) as rejected:
            request(path)
        assert rejected.value.code == 404, path
    for method, path in (("POST", "/ui/builder-session"), ("POST", "/ui/login"),
                         ("POST", "/build/api/rf_cloud_active"), ("DELETE", "/build/api/rf_cloud_active")):
        with pytest.raises(urllib.error.HTTPError) as rejected:
            request(path, method)
        assert rejected.value.code in (401, 403, 404, 405), path
    assert deployment[1].is_file()


@pytest.mark.parametrize("scenario", ["missing_config", "no_snapshot", "legacy_id", "invalid_graph"])
def test_no_backend_when_configuration_or_snapshot_is_incomplete(wrapper, deployment, scenario):
    app, local = wrapper
    config, snapshot, _ = deployment
    if scenario == "no_snapshot":
        snapshot.unlink()
    elif scenario == "legacy_id":
        config["workflow_id"] = "old-local-draft"
    elif scenario == "missing_config":
        del config["roboflow_api_key"]
    elif scenario == "invalid_graph":
        snapshot.write_text(json.dumps({"id": config["workflow_id"], "specification": {}}))
    from inference.edge.errors import EdgeError
    with pytest.raises((RuntimeError, ValueError, EdgeError)):
        app.setup({**local, **config})
        app.prepare_runtime()
    assert not hasattr(app, "_application")


def test_old_firmware_refreshes_graph_even_when_previous_snapshot_exists(
    wrapper, deployment, startup, monkeypatch
):
    app, local = wrapper
    config, snapshot, spec = deployment
    monkeypatch.delitem(sys.modules, "appmgr.workflow_download")
    monkeypatch.setattr(sys.modules["appmgr"], "__path__", [], raising=False)
    config.pop("workflow_id")
    app.setup({**local, **config})
    original = snapshot.read_bytes()

    def offline(_config):
        raise RuntimeError("download failed")

    monkeypatch.setattr(startup, "_download", offline)
    with pytest.raises(RuntimeError, match="download failed"):
        app.prepare_runtime()
    assert not hasattr(app, "_application")
    assert snapshot.read_bytes() == original
    updated = {"id": "rf_cloud_active", "name": "Updated", "config": json.dumps({"specification": spec})}
    monkeypatch.setattr(startup, "_download", lambda _config: updated)
    app.prepare_runtime()
    assert json.loads(snapshot.read_bytes()) == updated
    assert app._application.state.video.status()["frames"] > 0
