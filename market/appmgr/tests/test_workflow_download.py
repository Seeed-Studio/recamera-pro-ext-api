"""Roboflow management API contract. No live account or device required."""
import errno
import hashlib
import http.client
import json
import os
import ssl
import sys
from pathlib import Path
from unittest.mock import Mock

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
from appmgr import paths, workflow_download as download


VALUES = {"api_token": "device-private", "roboflow_api_key": "stored-private"}
BODY = {"workspace": "my-space", "workflow_id": "wf_example"}
SPEC = {"version": "1.0", "inputs": [{"type": "WorkflowImage", "name": "image"}],
        "steps": [], "outputs": []}


@pytest.fixture
def cloud(monkeypatch):
    factory = Mock()
    monkeypatch.setattr(download.http.client, "HTTPSConnection", factory)
    response = factory.return_value.getresponse.return_value
    response.status = 200
    response.length = None
    return factory, response


def test_list_is_authenticated_and_drops_cloud_metadata(cloud):
    factory, response = cloud
    response.read.return_value = json.dumps({"status": "ok", "workflows": [
        {"id": "wf_example", "url": "slow-webhooks", "name": "我的工作流",
         "owner": "stored-private", "config": "ignored"},
        {"id": "wf_2", "url": "https://unexpected.invalid", "name": "  "},
    ]}).encode()
    assert download.fetch(VALUES, {"workspace": "my-space", "api_key": ""}, listing=True) == {
        "workflows": [
            {"id": "wf_example", "url": "slow-webhooks", "name": "我的工作流"},
            {"id": "wf_2", "url": "wf_2", "name": "wf_2"},
        ]}
    assert factory.call_args.args == ("api.roboflow.com",)
    assert factory.call_args.kwargs["timeout"] == 15
    context = factory.call_args.kwargs["context"]
    assert context.verify_mode == ssl.CERT_REQUIRED and context.check_hostname
    factory.return_value.request.assert_called_once_with(
        "GET", "/my-space/workflows",
        headers={"Authorization": "Bearer stored-private", "Accept": "application/json"})
    response.read.assert_called_once_with(download.MAX_RESPONSE + 1)
    factory.return_value.close.assert_called_once()


@pytest.mark.parametrize("options,query", [
    ({}, ""), ({"draft": False, "workflow_version": ""}, ""),
    ({"draft": True}, "?draft=true"), ({"workflow_version": "v_2"}, "?workflow_version=v_2"),
])
def test_download_uses_requested_config_and_temporary_key(cloud, options, query):
    factory, response = cloud
    response.read.return_value = json.dumps({"workflow": {
        "name": "Traffic", "id": "server-id", "owner": "stored-private",
        "config": json.dumps({"specification": SPEC, "extra": "one-use-private"}),
        "lastVersionConfig": json.dumps({"specification": {"steps": ["other"]}}),
    }}).encode()
    values = VALUES.copy()
    body = {**BODY, **options, "api_key": "one-use-private"}
    assert download.fetch(values, body) == {"name": "Traffic", "specification": SPEC}
    assert values == VALUES
    factory.return_value.request.assert_called_once_with(
        "GET", "/my-space/workflows/wf_example" + query,
        headers={"Authorization": "Bearer one-use-private", "Accept": "application/json"})


@pytest.mark.parametrize("workflow", [
    {"config": {"specification": SPEC}}, {"config": SPEC}, {"specification": SPEC},
])
def test_compatible_cloud_envelopes_use_identifier_as_fallback_name(cloud, workflow):
    cloud[1].read.return_value = json.dumps({"workflow": workflow}).encode()
    assert download.fetch(VALUES, BODY) == {"name": "wf_example", "specification": SPEC}


@pytest.mark.parametrize("body", [
    None, [], {}, {"workspace": "example"},
    {**BODY, "endpoint": "https://example.invalid"},
    {**BODY, "workspace": "../other"}, {**BODY, "workspace": "x%2fy"},
    {**BODY, "workspace": "device-private"}, {**BODY, "workflow_id": "stored-private"},
    {**BODY, "workflow_id": "x?api_key=secret"}, {**BODY, "workflow_id": "x" * 129},
    {**BODY, "workflow_version": "x&draft=true"}, {**BODY, "workflow_version": None},
    {**BODY, "workflow_version": "v1", "draft": True}, {**BODY, "draft": 1},
    {**BODY, "draft": "true"}, {**BODY, "api_key": []}, {**BODY, "api_key": "x\r\nA: b"},
    {**BODY, "api_key": "a" * 513},
])
def test_reject_invalid_arguments_before_connecting(cloud, body):
    with pytest.raises(download.DownloadError, match="^invalid_request$"):
        download.fetch(VALUES, body)
    cloud[0].assert_not_called()


@pytest.mark.parametrize("values,body,listing,code", [
    ({}, BODY, False, "key_required"),
    (VALUES, {**BODY, "api_key": "device-private"}, False, "key_required"),
    ({**VALUES, "roboflow_api_key": "device-private"}, BODY, False, "key_required"),
    (VALUES, BODY, True, "invalid_request"),
    (VALUES, {"workspace": "test", "draft": False}, True, "invalid_request"),
    ({}, {"workspace": "test"}, True, "key_required"),
])
def test_no_device_credential_fallback_or_list_query_parameters(cloud, values, body, listing, code):
    with pytest.raises(download.DownloadError, match=code):
        download.fetch(values, body, listing=listing)
    cloud[0].assert_not_called()


@pytest.mark.parametrize("status,code", [
    (400, "invalid_request"), (401, "unauthorized"), (403, "forbidden"), (404, "not_found"),
    (429, "rate_limited"), (302, "cloud_unavailable"), (500, "cloud_unavailable"),
])
def test_error_bodies_are_never_reflected_and_redirects_never_followed(cloud, status, code):
    factory, response = cloud
    response.status = status
    response.read.return_value = b"stored-private"
    with pytest.raises(download.DownloadError) as caught:
        download.fetch(VALUES, BODY)
    assert str(caught.value) == caught.value.code == code
    assert caught.value.status == (502 if code == "cloud_unavailable" else status)
    response.read.assert_not_called()
    factory.return_value.request.assert_called_once()
    factory.return_value.close.assert_called_once()


@pytest.mark.parametrize("failure", [TimeoutError, ssl.SSLError, http.client.HTTPException])
def test_transport_errors_are_sanitized(cloud, failure):
    cloud[1].read.side_effect = failure("stored-private")
    with pytest.raises(download.DownloadError, match="^cloud_unavailable$") as caught:
        download.fetch(VALUES, BODY)
    assert caught.value.status == 503
    cloud[0].return_value.close.assert_called_once()


def test_response_size_limit(cloud):
    cloud[1].read.return_value = b"x" * (download.MAX_RESPONSE + 1)
    with pytest.raises(download.DownloadError, match="too_large") as caught:
        download.fetch(VALUES, BODY)
    assert caught.value.status == 413


def test_reject_oversized_or_truncated_content_length(cloud):
    response = cloud[1]
    response.length = download.MAX_RESPONSE + 1
    with pytest.raises(download.DownloadError, match="too_large"):
        download.fetch(VALUES, BODY)
    response.read.assert_not_called()
    response.length = 64
    response.read.return_value = b'{"workflows":[]}'
    with pytest.raises(download.DownloadError, match="cloud_unavailable"):
        download.fetch(VALUES, {"workspace": "team"}, listing=True)


@pytest.mark.parametrize("payload", [
    {"status": "error", "workflows": []}, {"workflows": {}},
    {"workflows": [None]}, {"workflows": [{"url": "../foo"}]},
])
def test_malformed_list_response(cloud, payload):
    cloud[1].read.return_value = json.dumps(payload).encode()
    with pytest.raises(download.DownloadError, match="invalid_workflow"):
        download.fetch(VALUES, {"workspace": "team"}, listing=True)


@pytest.mark.parametrize("raw", [
    b"not json", b"[]", b'{"workflow":null}', b'{"workflow":{"config":"bad"}}',
    b'{"workflow":{"config":{"specification":[]}}}', b'{"workflow":{"config":{"steps":{}}}}',
    b'{"workflow":{"config":{"steps":[{"api_key":"another-private"}]}}}',
    b'{"workflow":{"config":{"steps":[1e999]}}}', b'{"workflow":{"config":{"steps":["\\ud800"]}}}',
    b'{"workflow":{"lastVersionConfig":{"specification":{"steps":[]}}}}',
])
def test_malformed_workflows_cannot_be_saved(cloud, raw):
    cloud[1].read.return_value = raw
    with pytest.raises(download.DownloadError, match="^invalid_workflow$"):
        download.fetch(VALUES, BODY)


@pytest.mark.parametrize("secret", ["stored-private", "device-private", "one-use-private"])
def test_reject_echoed_credentials_in_list_and_nested_specification(cloud, secret):
    cloud[1].read.return_value = json.dumps({
        "workflows": [{"id": "wf_1", "name": "prefix " + secret}],
        "workflow": {"config": json.dumps({"specification": {
            **SPEC, "steps": [{"input": "token=" + secret}]}})},
    }).encode()
    body = {"workspace": "space", "api_key": "one-use-private"}
    with pytest.raises(download.DownloadError, match="^invalid_workflow$"):
        download.fetch(VALUES, body, listing=True)
    with pytest.raises(download.DownloadError, match="^invalid_workflow$"):
        download.fetch(VALUES, {**BODY, **body})


SETTINGS = {**VALUES, "roboflow_workspace": "my-space", "roboflow_workflow_id": "wf_example"}
APP = "inference-rv1126b"
DOC = {"id": "rf_cloud_active", "name": "当前工作流", "config": json.dumps({"specification": SPEC})}


@pytest.mark.parametrize("extra", [
    {}, {"workflow_parameters": '{"confidence":0.4}'},
    {"workflow_parameters": {"threshold": 0.6}, "video_source": "camera", "rtsp_url": ""},
    {"video_source": "rtsp", "rtsp_url": "rtsp://camera:pass@cam.local:8554/main"},
    {"video_source": "rtsp", "rtsp_url": "rtsps://[::1]/video"},
])
def test_validate_config_builds_only_a_cloud_selector(cloud, extra):
    assert download.validate_config({**SETTINGS, **extra}) == {**BODY, "workflow_version": "", "draft": False}
    cloud[0].assert_not_called()


@pytest.mark.parametrize("options,code", [
    ({"roboflow_workspace": " "}, "workspace_required"),
    ({"roboflow_workflow_id": ""}, "workflow_required"),
    ({"roboflow_workflow_id": "../other"}, "invalid_request"),
    ({"roboflow_api_key": " "}, "key_required"),
    ({"roboflow_api_key": VALUES["api_token"]}, "key_required"),
    ({"roboflow_api_key": "bad\nkey"}, "invalid_request"),
    ({"roboflow_draft": True, "roboflow_workflow_version": "v_1"}, "invalid_request"),
    ({"roboflow_draft": 1}, "invalid_request"),
    ({"roboflow_workflow_version": None}, "invalid_request"),
    ({"max_workflow_steps": 0}, "invalid_request"),
    ({"workflow_parameters": "invalid"}, "invalid_parameters"),
    ({"workflow_parameters": '["stored-private"]'}, "invalid_parameters"),
    ({"workflow_parameters": '{"param": 1e999}'}, "invalid_parameters"),
    ({"workflow_parameters": '{"param": NaN}'}, "invalid_parameters"),
    ({"video_source": "url"}, "invalid_video_source"),
    ({"video_source": "rtsp"}, "invalid_rtsp_url"),
    ({"video_source": "rtsp", "rtsp_url": "file:///tmp/secret"}, "invalid_rtsp_url"),
    ({"video_source": "rtsp", "rtsp_url": "rtsp://user:stored-private@foo:99999"}, "invalid_rtsp_url"),
    ({"video_source": "rtsp", "rtsp_url": "rtsp://[invalid/"}, "invalid_rtsp_url"),
    ({"video_source": "rtsp", "rtsp_url": "rtsp://cam\nstream/"}, "invalid_rtsp_url"),
])
def test_invalid_startup_config_never_contacts_cloud(cloud, options, code):
    with pytest.raises(download.DownloadError) as caught:
        download.prepare_document({**SETTINGS, **options})
    assert caught.value.status == 400
    assert str(caught.value) == caught.value.code == code
    cloud[0].assert_not_called()


@pytest.mark.parametrize("options,query", [
    ({"roboflow_workflow_version": " v2 "}, "?workflow_version=v2"),
    ({"roboflow_draft": True}, "?draft=true"),
])
def test_preparation_keeps_only_the_selected_definition_in_memory(cloud, options, query, tmp_path, monkeypatch):
    monkeypatch.setattr(paths, "APPDATA_DIR", str(tmp_path / "data"))
    factory, response = cloud
    response.read.return_value = json.dumps({"workflow": {
        "name": "当前工作流", "id": "cloud-id", "config": {"specification": SPEC, "owner": "stored-private"},
    }}).encode()
    values = {**SETTINGS, **options, "workflow_id": "old-local-id"}
    document = download.prepare_document(values)
    assert set(document) == {"id", "name", "config"}
    assert document["id"] == download.ACTIVE_ID == "rf_cloud_active"
    assert document["name"] == "当前工作流"
    assert json.loads(document["config"]) == {"specification": SPEC}
    assert factory.return_value.request.call_args.args == ("GET", "/my-space/workflows/wf_example" + query)
    assert values["workflow_id"] == "old-local-id"
    assert not (tmp_path / "data").exists()


@pytest.mark.parametrize("changes,code", [
    ({"inputs": []}, "single_image_required"),
    ({"inputs": [{"type": "WorkflowImage"}]}, "single_image_required"),
    ({"inputs": SPEC["inputs"] * 2}, "single_image_required"),
    ({"inputs": [None]}, "invalid_workflow"),
    ({"steps": [1]}, "invalid_workflow"),
    ({"steps": [{}]}, "unsupported_workflow"),
    ({"outputs": {}}, "invalid_workflow"),
    ({"dynamic_blocks_definitions": [{}]}, "unsupported_workflow"),
    ({"steps": [{}] * 129}, "too_large"),
    ({"notes": "中" * (download.MAX_DOCUMENT // 3)}, "too_large"),
])
def test_invalid_or_oversize_definition_cannot_be_activated(cloud, changes, code):
    cloud[1].read.return_value = json.dumps({
        "workflow": {"config": {"specification": {**SPEC, **changes}}},
    }, ensure_ascii=False).encode()
    with pytest.raises(download.DownloadError, match=code):
        download.prepare_document(SETTINGS)


def test_prepare_document_blocks_unsupported_runtime_blocks_with_reason(cloud, tmp_path, monkeypatch):
    monkeypatch.setattr(paths, "VENVS_DIR", str(tmp_path / "venvs"))
    catalog = (
        tmp_path / "venvs" / APP / "current" / "lib" / "python3.11" / "site-packages"
        / "inference" / "core" / "workflows" / "core_steps" / "catalog_rv1126b.py"
    )
    catalog.parent.mkdir(parents=True)
    catalog.write_text(
        'BLOCK_TYPE_TO_MODULE = {"roboflow_core/roboflow_object_detection_model@v3": "m"}\n'
        'UNAVAILABLE_DEPENDENCIES = {"formatters/csv": "pandas"}\n'
    )
    cloud[1].read.return_value = json.dumps({
        "workflow": {"config": {"specification": {
            **SPEC,
            "steps": [
                {"type": "roboflow_core/roboflow_object_detection_model@v3", "name": "det"},
                {"type": "roboflow_core/glm_ocr@v1", "name": "ocr"},
            ],
        }}},
    }).encode()
    with pytest.raises(download.DownloadError) as exc:
        download.prepare_document(SETTINGS, app_id=APP)
    assert exc.value.code == "unsupported_workflow_block|reason=gpu_vlm|blocks=roboflow_core/glm_ocr@v1"

    cloud[1].read.return_value = json.dumps({
        "workflow": {"config": {"specification": {
            **SPEC,
            "steps": [{"type": "roboflow_core/csv_formatter@v1", "name": "csv"}],
        }}},
    }).encode()
    with pytest.raises(download.DownloadError) as exc:
        download.prepare_document(SETTINGS, app_id=APP)
    assert exc.value.code == "unsupported_workflow_block|reason=missing_dep|blocks=roboflow_core/csv_formatter@v1"


@pytest.fixture
def snapshot(tmp_path, monkeypatch):
    root = tmp_path / "appdata"
    monkeypatch.setattr(paths, "APPDATA_DIR", str(root))
    return root / APP / "workflows" / (hashlib.sha256(DOC["id"].encode()).hexdigest() + ".json")


def test_startup_writes_only_the_fixed_document_and_preserves_existing_snapshots(snapshot):
    download.save_document(APP, DOC)
    assert json.loads(snapshot.read_bytes()) == DOC
    assert snapshot.stat().st_mode & 0o777 == 0o600
    other = snapshot.with_name("a" * 64 + ".json")
    other.write_text('{"id":"other"}')
    old = snapshot.stat()
    updated = {**DOC, "name": "Updated"}
    download.save_document(APP, updated)
    assert json.loads(snapshot.read_bytes()) == updated
    assert not os.path.samestat(old, snapshot.stat())
    assert other.read_text() == '{"id":"other"}'
    assert set(snapshot.parent.iterdir()) == {snapshot, other}


@pytest.mark.parametrize("app,doc,code", [
    ("../demo", DOC, "invalid_request"),
    (APP, {**DOC, "id": "other"}, "invalid_workflow"),
    (APP, {**DOC, "api_key": "extra"}, "invalid_workflow"),
    (APP, {**DOC, "config": "x" * download.MAX_DOCUMENT}, "too_large"),
])
def test_save_rejects_unmanaged_paths_and_documents_before_touching_disk(snapshot, app, doc, code):
    with pytest.raises(download.DownloadError, match=code):
        download.save_document(app, doc)
    assert not Path(paths.APPDATA_DIR).exists()


@pytest.mark.parametrize("level", ["root", "app", "workflows", "target", "other"])
def test_save_never_traverses_symlinks(snapshot, tmp_path, level):
    victim = tmp_path / "victim"
    victim.mkdir()
    private = victim / "private"
    private.write_bytes(b"untouched")
    link = {"root": snapshot.parents[2], "app": snapshot.parents[1], "workflows": snapshot.parent,
            "target": snapshot, "other": snapshot.with_name("b" * 64 + ".json")}[level]
    link.parent.mkdir(exist_ok=True, parents=True)
    link.symlink_to(private if level in ("target", "other") else victim)
    with pytest.raises(download.DownloadError, match="storage_unavailable"):
        download.save_document(APP, DOC)
    assert link.is_symlink()
    assert set(victim.iterdir()) == {private}
    assert private.read_bytes() == b"untouched"


@pytest.mark.parametrize("size,count", [
    (1, 32), (256 * 1024, 3), (256 * 1024 + 1, 1),
])
def test_save_respects_engine_storage_limits(snapshot, size, count):
    snapshot.parent.mkdir(parents=True)
    for i in range(count):
        (snapshot.parent / f"{i:064x}.json").write_bytes(b"x" * size)
    with pytest.raises(download.DownloadError, match="storage_limit") as caught:
        download.save_document(APP, DOC)
    assert caught.value.status == 413
    assert not snapshot.exists()


def test_replacing_active_snapshot_does_not_require_an_extra_slot(snapshot):
    download.save_document(APP, DOC)
    for i in range(31):
        (snapshot.parent / f"{i:064x}.json").write_text("{}")
    download.save_document(APP, {**DOC, "name": "New"})
    assert json.loads(snapshot.read_text())["name"] == "New"


@pytest.mark.parametrize("error,code", [(errno.ENOSPC, "storage_limit"), (errno.EACCES, "storage_unavailable")])
def test_failed_replace_leaves_old_snapshot_intact(snapshot, monkeypatch, error, code):
    download.save_document(APP, DOC)
    old = snapshot.read_bytes()
    monkeypatch.setattr(os, "replace", Mock(side_effect=OSError(error, "do not reflect this detail")))
    with pytest.raises(download.DownloadError, match=code) as caught:
        download.save_document(APP, {**DOC, "name": "New"})
    assert str(caught.value) == code
    assert snapshot.read_bytes() == old
    assert list(snapshot.parent.iterdir()) == [snapshot]
