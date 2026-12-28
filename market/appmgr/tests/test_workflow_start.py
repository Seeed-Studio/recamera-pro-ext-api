"""Exercise cloud admission through AppMgr's real coordinator and mutation gate."""
import json
import sys
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

ROOT = Path(__file__).resolve().parents[3]
sys.path.insert(0, str(ROOT / "market"))
from appmgr import config, paths, server, state, supervisor, workflow_download as cloud
from appmgr import workflow_start, workflow_ui
from .test_multi_app_coordinator import FakeInferenceRegistry, FakeSupervisor, _manifest


APP = "inference-rv1126b"
SETTINGS = {"roboflow_workspace": "team", "roboflow_workflow_id": "inspect",
            "roboflow_api_key": "private-cloud-key"}


def definition(name):
    return {"workflow": {"name": name, "config": {"specification": {
        "version": "1.0", "inputs": [{"name": "image", "type": "WorkflowImage"}],
        "steps": [], "outputs": [{"name": "output", "type": "JsonField", "selector": "$inputs.image"}],
    }}}}


@pytest.fixture
def device(tmp_path, monkeypatch):
    for attr, value in {
        "APPS_DIR": tmp_path / "apps", "APPDATA_DIR": tmp_path / "data",
        "APPMGR_DIR": tmp_path / "appmgr", "STATE_FILE": tmp_path / "apps" / "state.json",
        "KIT_DIR": ROOT / "kit", "RESULT_GATEWAY_SOCK": tmp_path / "result.sock",
        "INFERENCE_SERVICE_SOCK": tmp_path / "inference.sock",
    }.items():
        monkeypatch.setattr(paths, attr, str(value))
    paths.ensure_dirs()
    state.save({"active_app": None, "active_version": None})
    manifest = json.loads((ROOT / "apps" / APP / "manifest.json").read_text())
    for man in (manifest, _manifest("other")):
        directory = Path(paths.app_dir(man["id"]))
        directory.mkdir()
        (directory / "manifest.json").write_text(json.dumps(man))
    config.write_user_config(APP, SETTINGS)

    monkeypatch.setattr(server, "_service_stopping", False)
    monkeypatch.setattr(server, "_manifest_cache", {})
    monkeypatch.setattr(server, "_result_hub_instance", None)
    monkeypatch.setattr(server, "_coordinator_instance", None)
    monkeypatch.setattr(server, "_coordinator_layout", None)
    monkeypatch.setattr(server, "_workflow_startup", workflow_start.Startup())
    monkeypatch.setattr(server.memory_guard, "check_admission", lambda: None)
    coord = server._coordinator()
    coord.ipc_dependency_probe = lambda _plan: {"available": True}
    coord.dependency_probe = lambda _socket: {"available": True}
    coord.resources._runtime_probe = lambda: {"mem_available_mb": 2048, "storage_free_mb": 4096}
    coord.inference_registry = FakeInferenceRegistry()
    fake = FakeSupervisor()
    for attr in ("is_running", "last_exit", "stop", "has_run_record"):
        monkeypatch.setattr(supervisor, attr, getattr(fake, attr))
    snapshots = []

    def launch(app_id, **identity):
        if app_id == APP:
            # A real child reads the configured selector and file during setup,
            # before signaling READY or returning a PID to AppCoordinator.
            values = config.effective_values(manifest, APP)
            assert values["workflow_id"] == cloud.ACTIVE_ID
            data = workflow_ui.workflows(manifest, APP, include_documents=True)
            doc, = [row["document"] for row in data["workflows"] if row["id"] == cloud.ACTIVE_ID]
            snapshots.append(doc)
        return fake.start(app_id, **identity)

    monkeypatch.setattr(supervisor, "start", launch)
    read = Mock(return_value=definition("First"))
    monkeypatch.setattr(cloud, "_read", read)
    return SimpleNamespace(fake=fake, snapshots=snapshots, read=read, coord=coord, manifest=manifest)


def reconcile(device):
    with server.busy_gate():
        return device.coord.reconcile_one(
            APP, manifest=device.manifest, now=time.time() + 2,
            launch=server._managed_launch(APP, "reconcile", device.manifest))


@contextmanager
def blocked_start(device):
    entered = threading.Event()
    release = threading.Event()

    def delayed(*_args):
        entered.set()
        assert release.wait(5), "test did not release cloud response"
        return definition("Delayed")

    device.read.side_effect = delayed
    with ThreadPoolExecutor(max_workers=1) as worker:
        future = worker.submit(server.do_start, APP)
        try:
            assert entered.wait(3), "download did not start"
            yield future
        finally:
            release.set()


def test_start_downloads_before_launch_and_restart_refreshes_once(device):
    first = server.do_start(APP)
    assert first["observed_state"] == "running" and first["started"] is True
    assert first["pid"] == device.fake.is_running(APP)
    device.read.assert_called_once_with("/team/workflows/inspect", SETTINGS["roboflow_api_key"])
    assert server.do_start(APP)["pid"] == first["pid"]
    assert device.read.call_count == 1
    device.read.return_value = definition("Second")
    second = server.do_restart(APP)
    assert second["generation"] > first["generation"]
    assert second["pid"] != first["pid"] and second["observed_state"] == "running"
    assert second["started"] is True
    assert device.read.call_count == 2
    assert [d["name"] for d in device.snapshots] == ["First", "Second"]
    assert workflow_ui.workflows(device.manifest, APP)["workflows"] == [
        {"id": cloud.ACTIVE_ID, "name": "Second"}]


def test_running_configuration_change_restarts_with_the_new_definition(device):
    first = server.do_start(APP)
    device.read.return_value = definition("New version")
    change = {"roboflow_workflow_id": " inspect-new ", "roboflow_workflow_version": "v2"}
    result = server.do_set_config(APP, change)
    assert result["saved"] and result["applied"] == "restart" and result["restarted"]
    assert state.get_app(APP)["pid"] != first["pid"]
    assert state.get_app(APP)["observed_state"] == "running"
    assert [call.args[0] for call in device.read.call_args_list] == [
        "/team/workflows/inspect", "/team/workflows/inspect-new?workflow_version=v2"]
    assert [doc["name"] for doc in device.snapshots] == ["First", "New version"]
    assert config.load_user_config(APP)["roboflow_workflow_id"] == "inspect-new"
    same = server.do_set_config(APP, change)
    assert same["noop"] and not same["restarted"]
    assert device.read.call_count == 2 and len(device.fake.starts) == 2


def test_failed_configuration_restart_does_not_report_success_or_reuse_old_definition(device):
    server.do_start(APP)
    device.read.side_effect = cloud.DownloadError("not_found", 404)
    with pytest.raises(supervisor.SupervisorError, match="not_found"):
        server.do_set_config(APP, {"roboflow_workflow_id": "missing"})
    assert device.read.call_args.args[0] == "/team/workflows/missing"
    assert state.get_app(APP)["observed_state"] == "failed"
    assert not device.fake.running
    assert [doc["name"] for doc in device.snapshots] == ["First"]


@pytest.mark.parametrize("overrides,code", [
    ({"roboflow_workspace": ""}, "workspace_required"),
    ({"roboflow_workflow_id": ""}, "workflow_required"),
    ({"roboflow_api_key": ""}, "key_required"),
    ({"workflow_parameters": "[]"}, "invalid_parameters"),
    ({"video_source": "rtsp", "rtsp_url": "not a stream"}, "invalid_rtsp_url"),
])
def test_invalid_config_stops_before_network_and_spawn(device, overrides, code):
    config.write_user_config(APP, overrides)
    with pytest.raises(supervisor.SupervisorError, match=code):
        server.do_start(APP)
    record = state.get_app(APP)
    assert record["observed_state"] == "failed"
    assert not record["pid"] and not record["allocations"]
    assert record["dependency"]["retryable"] is False
    assert not device.fake.starts
    device.read.assert_not_called()
    reconcile(device)
    device.read.assert_not_called()


@pytest.mark.parametrize("failure,code", [
    (cloud.DownloadError("unauthorized", 401), "unauthorized"),
    (RuntimeError("private-cloud-key"), "cloud_unavailable"),
])
def test_failed_restart_cannot_run_the_previous_snapshot(device, failure, code):
    server.do_start(APP)
    device.read.side_effect = failure
    with pytest.raises(supervisor.SupervisorError, match=code) as exc:
        server.do_restart(APP)
    assert "private-cloud-key" not in str(exc.value)
    assert "private-cloud-key" not in Path(paths.STATE_FILE).read_text()
    assert state.get_app(APP)["observed_state"] == "failed"
    assert not device.fake.running and len(device.fake.starts) == 1
    assert workflow_ui.workflows(device.manifest, APP)["workflows"][0]["name"] == "First"
    device.read.side_effect = None
    device.read.return_value = definition("Recovered")
    assert server.do_start(APP)["observed_state"] == "running"
    assert [d["name"] for d in device.snapshots] == ["First", "Recovered"]


def test_cloud_io_does_not_hold_mutation_gate_or_allocate_devices(device):
    with blocked_start(device) as future:
        other = server.do_start("other", _busy_timeout=1)
        assert other["observed_state"] == "running"
        record = state.get_app(APP)
        assert record["observed_state"] == "waiting_dependency"
        assert not record["allocations"] and not record["pid"]
        assert not future.done() and not device.snapshots
    assert future.result()["observed_state"] == "running"
    assert [key for key, _ in device.fake.starts] == ["other", APP]
    assert device.read.call_count == 1


def test_stop_during_download_cancels_publication_and_launch(device):
    with blocked_start(device) as future:
        assert server.do_stop(APP, _busy_timeout=1)["observed_state"] == "stopped"
    with pytest.raises(supervisor.SupervisorError, match="cancelled"):
        future.result()
    assert not device.fake.starts
    assert state.get_app(APP)["desired_state"] == "stopped"
    assert not workflow_ui.workflows(device.manifest, APP)["workflows"]
    assert config.load_user_config(APP) == SETTINGS


def test_late_response_cannot_overwrite_new_generation(device):
    with blocked_start(device) as future:
        server.do_stop(APP, _busy_timeout=1)
        device.read.side_effect = None
        device.read.return_value = definition("New generation")
        started = server.do_start(APP)
    with pytest.raises(supervisor.SupervisorError, match="cancelled"):
        future.result()
    assert state.get_app(APP)["pid"] == started["pid"]
    assert [doc["name"] for doc in device.snapshots] == ["New generation"]
    assert workflow_ui.workflows(device.manifest, APP)["workflows"][0]["name"] == "New generation"


def test_changed_selector_discards_download_before_writing_any_snapshot(device):
    with blocked_start(device) as future:
        with server.busy_gate(wait_timeout=1):
            config.write_user_config(APP, {"roboflow_workflow_id": "changed"})
            device.read.side_effect = None
            device.read.return_value = definition("Changed")
    result = future.result()
    if result.get("pending"):
        assert not result["started"] and not device.fake.starts
        assert not workflow_ui.workflows(device.manifest, APP)["workflows"]
        assert server._workflow_startup.request.done.wait(2)
        result = reconcile(device)
    assert result["observed_state"] == "running"
    assert [call.args[0] for call in device.read.call_args_list] == [
        "/team/workflows/inspect", "/team/workflows/changed"]
    assert [doc["name"] for doc in device.snapshots] == ["Changed"]


def test_manifest_changed_during_download_cannot_start_old_package(device):
    with blocked_start(device) as future:
        with server.busy_gate(wait_timeout=1):
            file = Path(paths.app_dir(APP)) / "manifest.json"
            file.write_text(json.dumps({**device.manifest, "version": "99.0.0"}))
    with pytest.raises(supervisor.SupervisorError, match="changed"):
        future.result()
    assert not device.fake.starts
    assert not workflow_ui.workflows(device.manifest, APP)["workflows"]


def test_timeout_does_not_publish_a_late_response(device, monkeypatch):
    monkeypatch.setattr(workflow_start, "TIMEOUT", 0.2)
    with blocked_start(device) as future:
        with pytest.raises(supervisor.SupervisorError, match="cloud_unavailable"):
            future.result(timeout=2)
    assert server._workflow_startup.request.done.wait(2)
    assert state.get_app(APP)["observed_state"] == "failed"
    assert not device.fake.starts
    assert not workflow_ui.workflows(device.manifest, APP)["workflows"]


def test_boot_download_that_finishes_after_deadline_before_next_probe_is_rejected(device):
    release = threading.Event()

    def delayed(*_args):
        assert release.wait(5)
        return definition("Expired")

    device.read.side_effect = delayed
    state.set_desired(APP, "running", version=device.manifest["version"], launch_mode="managed")
    try:
        with server.busy_gate():
            server._boot_restore_locked()
        assert state.get_app(APP)["observed_state"] == "waiting_dependency"
        request = server._workflow_startup.request
        # Reconciliation only samples the worker periodically. Simulate a
        # response arriving between the deadline and the next sample.
        request.deadline = time.monotonic() - 1
    finally:
        release.set()
    assert request.done.wait(2)
    result = reconcile(device)
    assert result["observed_state"] == "failed"
    assert "cloud_unavailable" in result["reason"]
    assert not device.fake.starts
    assert not workflow_ui.workflows(device.manifest, APP)["workflows"]


def test_boot_restore_and_admission_retries_share_one_download(device):
    device.coord.dependency_probe = lambda _socket: {"available": False, "error": "not ready"}
    state.set_desired(APP, "running", version=device.manifest["version"], launch_mode="managed")
    with server.busy_gate():
        server._boot_restore_locked()
    first = state.get_app(APP)
    assert first["observed_state"] == "waiting_dependency"
    assert server._workflow_startup.request.done.wait(2)
    assert reconcile(device)["observed_state"] == "waiting_dependency"
    assert not device.fake.starts
    device.coord.dependency_probe = lambda _socket: {"available": True}
    resumed = reconcile(device)
    assert resumed["observed_state"] == "running" and resumed["pid"]
    assert resumed["generation"] == first["generation"]
    assert device.read.call_count == 1


def test_wait_for_resources_is_not_reported_as_started(device):
    normal_capacity = device.coord.resources._runtime_probe
    device.coord.resources._runtime_probe = lambda: {"mem_available_mb": 10, "storage_free_mb": 4096}
    result = server.do_start(APP)
    assert result["observed_state"] == "waiting_resource"
    assert result["pending"] is True and result["started"] is False and not result["pid"]
    assert not device.fake.starts
    device.coord.resources._runtime_probe = normal_capacity
    assert reconcile(device)["observed_state"] == "running"
    assert device.read.call_count == 1


def test_snapshot_storage_failure_prevents_launch_and_selector_update(device, tmp_path):
    workflow_dir = Path(paths.appdata_dir(APP)) / "workflows"
    workflow_dir.symlink_to(tmp_path, target_is_directory=True)
    with pytest.raises(supervisor.SupervisorError, match="storage_unavailable"):
        server.do_start(APP)
    assert state.get_app(APP)["observed_state"] == "failed"
    assert config.load_user_config(APP) == SETTINGS
    assert not device.fake.starts


def test_engine_readiness_failure_is_not_a_successful_start(device, monkeypatch):
    monkeypatch.setattr(supervisor, "start", Mock(side_effect=supervisor.SupervisorError("no first frame")))
    with pytest.raises(supervisor.SupervisorError, match="no first frame"):
        server.do_start(APP)
    assert device.read.call_count == 1
    record = state.get_app(APP)
    assert record["observed_state"] == "failed"
    assert not record["pid"] and not record["allocations"]


@pytest.fixture
def operations(device, monkeypatch):
    manager = server.appoperations.OperationManager(paths.operation_state_file())
    monkeypatch.setattr(server, "_operation_manager", lambda: manager)
    try:
        yield manager
    finally:
        manager.close()


def run_action(operations, action):
    operation = server.do_v1_lifecycle(APP, action)["operation"]
    deadline = time.monotonic() + 3
    while time.monotonic() < deadline:
        current = next(op for op in operations.list() if op["id"] == operation["id"])
        if current["status"] in server.appoperations.TERMINAL:
            return current
        time.sleep(.005)
    pytest.fail("timed out waiting for lifecycle operation")


def test_v1_validates_settings_before_queue_and_confirms_ready(device, operations):
    config.write_user_config(APP, {"roboflow_api_key": None})
    for action in ("start", "restart"):
        with pytest.raises(ValueError, match="key_required"):
            server.do_v1_lifecycle(APP, action)
    assert not operations.list() and not device.fake.starts
    config.write_user_config(APP, SETTINGS)
    started = run_action(operations, "start")
    assert started["status"] == "succeeded"
    assert started["result"]["started"] and started["result"]["pid"]
    device.read.side_effect = cloud.DownloadError("forbidden", 403)
    failed = run_action(operations, "restart")
    assert failed["status"] == "failed" and "forbidden" in failed["error"]
    assert not device.fake.running
    assert SETTINGS["roboflow_api_key"] not in json.dumps(operations.list())


def test_v1_model_wait_is_not_success_and_resumes_without_downloading_again(device, operations, monkeypatch):
    manager = server.workflow_models.Manager()
    monkeypatch.setattr(server.workflow_models, "manager", manager)
    spec = device.read.return_value["workflow"]["config"]["specification"]
    spec["steps"] = [{"type": "ObjectDetectionModel", "model_id": "detector/2"}]
    waiting = run_action(operations, "start")
    assert waiting["status"] == "completed" and waiting["message"] == "waiting_dependency"
    assert not waiting["result"]["started"] and not device.fake.starts
    assert not operations.active_for(APP)
    task, = manager._jobs(APP)
    assert task["model_id"] == "detector/2"
    manager._save(task, state="awaiting_login")
    assert reconcile(device)["observed_state"] == "waiting_dependency"
    monkeypatch.setattr(server.workflow_models.contract, "bindings",
                        lambda _: [{"model_id": "detector/2"}])
    assert reconcile(device)["observed_state"] == "running"
    assert device.read.call_count == 1 and len(device.fake.starts) == 1
