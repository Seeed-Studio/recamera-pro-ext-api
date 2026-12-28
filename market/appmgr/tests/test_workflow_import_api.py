"""Cloud list and configuration through App Center, with the engine stopped."""
import http.client
import json
import sys
import threading
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

ROOT = Path(__file__).resolve().parents[3]
sys.path.insert(0, str(ROOT / "market"))
from appmgr import config, paths, server, state, workflow_download


APP = "inference-rv1126b"
SETTINGS = {"roboflow_api_key": "configured-only", "roboflow_workspace": "team",
            "roboflow_workflow_id": "inspect"}
LISTING = {"workflows": [{"id": "flow-id", "name": "Inspect", "url": "inspect"}]}


@pytest.fixture
def api(tmp_path, monkeypatch):
    for name in ("APPS_DIR", "APPDATA_DIR", "APPMGR_DIR", "STATE_FILE"):
        monkeypatch.setattr(paths, name, str(tmp_path / name))
    paths.ensure_dirs()
    monkeypatch.setattr(server, "_manifest_cache", {})
    monkeypatch.setattr(server, "_service_stopping", False)
    monkeypatch.setattr(server.supervisor, "is_running", lambda _: None)
    monkeypatch.setattr(server, "_builtin_app_view", lambda _: {"running": False})
    monkeypatch.setattr(server, "_acousticslab_app_view", lambda _: {"running": False})
    operations = Mock()
    operations.active_for.return_value = None
    monkeypatch.setattr(server, "_operation_manager", lambda: operations)
    manifest = Path(paths.app_dir(APP)) / "manifest.json"
    manifest.parent.mkdir()
    manifest.write_bytes((ROOT / "apps" / APP / "manifest.json").read_bytes())
    read = Mock(return_value=LISTING)
    monkeypatch.setattr(workflow_download, "_read", read)
    with server._AppHTTPServer(("127.0.0.1", 0), server._Handler) as httpd:
        thread = threading.Thread(target=httpd.serve_forever, args=(0.01,), daemon=True)
        thread.start()

        def request(method, path, body=None, content_type="application/json", app_id=APP):
            connection = http.client.HTTPConnection("127.0.0.1", httpd.server_port, timeout=5)
            try:
                connection.request(method, f"/api/app-center/v1/apps/{app_id}/{path}",
                                   json.dumps(body) if body is not None else None,
                                   {"Content-Type": content_type})
                response = connection.getresponse()
                data = response.read()
                assert not any(secret in data for secret in (b"configured-only", b"request-only"))
                return response.status, json.loads(data)
            finally:
                connection.close()

        try:
            yield SimpleNamespace(request=request, read=read, manifest=manifest)
        finally:
            httpd.shutdown()
            thread.join(timeout=2)


def test_stopped_config_masks_key_and_preserves_it_on_partial_edits(api):
    status, payload = api.request("GET", "config")
    assert status == 200
    assert payload["workflow_ui"] == {"version": 1, "configured": False, "api_key_saved": False}
    assert api.request("PUT", "config", {"values": {"roboflow_workspace": "team"}})[0] == 400
    assert not config.load_user_config(APP)
    status, payload = api.request("PUT", "config", {"values": {k: f" {v} " for k, v in SETTINGS.items()}})
    assert status == 200 and payload["saved"] and not payload["restarted"]
    assert "roboflow_api_key" not in payload["config"]
    assert config.load_user_config(APP) == SETTINGS
    assert api.request("PUT", "config", {"values": {"roboflow_workflow_id": "new"}})[0] == 200
    assert api.request("PUT", "config", {"values": {"workflow_parameters": "[]"}})[0] == 400
    assert api.request("PUT", "config", {"values": {"workflow_id": "stale"}})[0] == 400
    status, payload = api.request("GET", "config")
    assert payload["workflow_ui"] == {"version": 1, "configured": True, "api_key_saved": True}
    assert payload["values"]["roboflow_api_key"] == ""
    assert payload["values"]["roboflow_workflow_id"] == "new"
    assert payload["values"]["workflow_parameters"] == "{}"
    assert config.load_user_config(APP)["roboflow_api_key"] == SETTINGS["roboflow_api_key"]
    api.read.assert_not_called()


def test_old_installation_can_configure_without_changing_installed_schema(api):
    old = {"id": APP, "version": "0.3.12", "x-workflow-ui": {"version": 1},
           "config_schema": {"groups": [
               {"key": "workflow", "items": [{"key": "workflow_id", "type": "string"}]},
               {"key": "access", "items": [{"key": "roboflow_api_key", "type": "password"}]}]}}
    api.manifest.write_text(json.dumps(old))
    config.write_user_config(APP, {"roboflow_api_key": SETTINGS["roboflow_api_key"], "workflow_id": "local"})
    status, payload = api.request("GET", "config")
    assert status == 200 and not payload["workflow_ui"]["configured"]
    assert payload["workflow_ui"]["api_key_saved"]
    assert "workflow_id" not in payload["values"]
    assert api.request("PUT", "config", {"values": {"roboflow_workspace": "team",
                                                     "roboflow_workflow_id": "inspect"}})[0] == 200
    assert api.request("GET", "config")[1]["workflow_ui"]["configured"]
    assert json.loads(api.manifest.read_text()) == old


def test_list_reports_configuration_and_does_not_promise_ready_from_pid(api, monkeypatch):
    record = {"desired_state": "running", "observed_state": "starting", "pid": 123}
    monkeypatch.setattr(state, "get_app", lambda _: dict(record))
    monkeypatch.setattr(server.supervisor, "is_running", lambda _: record["pid"])
    app = server.do_v1_apps()["apps"][-1]
    assert app["id"] == APP and app["status"] == "starting" and not app["running"]
    assert not app["workflow_configured"] and app["workflow_config_error"]
    config.write_user_config(APP, SETTINGS)
    record.update(pid=None, observed_state="waiting_dependency")
    app = server.do_v1_apps()["apps"][-1]
    assert app["workflow_configured"] and not app["workflow_config_error"]
    assert app["status"] == "waiting_dependency" and not app["running"]
    assert "configured-only" not in json.dumps(app)
    record.update(pid=123, observed_state="running")
    assert server.do_v1_apps()["apps"][-1]["running"]


def test_cloud_list_accepts_one_time_or_saved_key_while_stopped(api):
    def listing(**values):
        return api.request("POST", "workflows/cloud-list", {"workspace": "team", **values})
    assert listing()[0] == 400
    api.read.assert_not_called()
    assert listing(api_key="request-only") == (200, LISTING)
    api.read.assert_called_once_with("/team/workflows", "request-only")
    assert not config.load_user_config(APP)
    config.write_user_config(APP, SETTINGS)
    assert listing() == (200, LISTING)
    api.read.assert_called_with("/team/workflows", "configured-only")
    api.read.side_effect = workflow_download.DownloadError("unauthorized", 401)
    status, result = listing()
    assert status == 403 and result["code"] == "unauthorized"


def test_only_bounded_json_and_declared_application_can_query(api):
    path = "workflows/cloud-list"
    body = {"workspace": "team", "api_key": "request-only"}
    assert api.request("POST", path, body, content_type="text/plain")[0] == 400
    assert api.request("POST", path, {**body, "api_key": "x" * 8192})[0] == 400
    assert api.request("POST", path, body, app_id="not-installed")[0] == 404
    api.manifest.write_text(json.dumps({"id": APP}))
    assert api.request("POST", path, body)[0] == 400
    api.read.assert_not_called()


@pytest.mark.parametrize("old_action", ["editor-session", "download"])
def test_editor_and_manual_download_routes_are_removed(api, old_action):
    assert api.request("POST", "workflows/" + old_action, {})[0] == 404
    api.read.assert_not_called()
