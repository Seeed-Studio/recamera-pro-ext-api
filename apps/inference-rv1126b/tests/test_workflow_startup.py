"""Network-free checks for the package's compatibility path on older firmware."""

import json
import ssl
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest


def test_schema_lists_the_cloud_selection_first_without_a_local_id():
    manifest = json.loads((Path(__file__).resolve().parents[1] / "manifest.json").read_text())
    groups = manifest["config_schema"]["groups"]
    assert groups[0]["key"] == "workflow"
    assert [(item["key"], item["type"], item["default"]) for item in groups[0]["items"][:5]] == [
        ("roboflow_api_key", "password", ""),
        ("roboflow_workspace", "string", ""),
        ("roboflow_workflow_id", "string", ""),
        ("roboflow_workflow_version", "string", ""),
        ("roboflow_draft", "boolean", False),
    ]
    assert not any(field["key"] == "workflow_id" for group in groups for field in group["items"])


@pytest.mark.parametrize("fields", [
    {"roboflow_api_key": " "}, {"roboflow_api_key": "test\nkey"},
    {"roboflow_workspace": " "}, {"roboflow_workflow_id": " "},
    {"roboflow_workspace": "../bad"}, {"roboflow_workflow_id": "bad?query"},
    {"roboflow_workflow_version": "1", "roboflow_draft": True},
    {"roboflow_draft": "false"}, {"roboflow_workflow_id": "test-cloud-key"},
    {"api_token": "test-cloud-key"},
])
def test_invalid_selection_fails_without_echoing_key(startup, deployment, fields):
    with pytest.raises(ValueError) as error:
        startup.validate_config({**deployment[0], **fields})
    assert "test-cloud-key" not in str(error.value)


@pytest.fixture
def cloud(startup, deployment, monkeypatch):
    # Ordinary SDK CI needs no engine or certifi installation.
    monkeypatch.setitem(sys.modules, "certifi", SimpleNamespace(where=lambda: None))
    reply = SimpleNamespace(
        status=200, length=None, requests=[],
        body=json.dumps({"workflow": {
            "config": json.dumps({"specification": deployment[2]}),
            "lastVersionConfig": {"specification": {"steps": ["wrong"]}},
        }}).encode(),
    )

    class Connection:
        def __init__(self, host, *, timeout, context):
            assert host == "api.roboflow.com" and 0 < timeout < 20
            assert context.check_hostname and context.verify_mode == ssl.CERT_REQUIRED

        def request(self, method, path, headers):
            reply.requests.append((method, path, headers))

        def getresponse(self):
            if reply.status == -1:
                raise OSError("Example failure: test-cloud-key")
            reply.read = lambda size: reply.body[:size]
            return reply

        def close(self):
            pass

    monkeypatch.setattr(startup.http.client, "HTTPSConnection", Connection)
    return reply


@pytest.mark.parametrize("fields,query", [
    ({}, ""),
    ({"roboflow_draft": True}, "?draft=true"),
    ({"roboflow_workflow_version": " 1234 "}, "?workflow_version=1234"),
])
def test_legacy_download_uses_the_selected_version_and_auth_header(
    startup, deployment, cloud, fields, query
):
    config = startup.validate_config({**deployment[0], **fields})
    doc = startup._download(config)
    assert len(cloud.requests) == 1
    method, path, headers = cloud.requests[0]
    assert method == "GET"
    assert path == "/test-workspace/workflows/camera-test" + query
    assert headers["Authorization"] == "Bearer test-cloud-key"
    assert "test-cloud-key" not in json.dumps(doc)
    assert json.loads(doc["config"])["specification"] == deployment[2]
    assert doc["id"] == "rf_cloud_active"


@pytest.mark.parametrize("scenario", [
    "redirect", "forbidden", "network", "reflected", "literal", "truncated", "oversize", "invalid",
])
def test_legacy_download_rejects_redirects_bad_responses_and_embedded_keys(
    startup, deployment, cloud, scenario
):
    if scenario in {"redirect", "forbidden", "network"}:
        cloud.status = {"redirect": 302, "forbidden": 403, "network": -1}[scenario]
    elif scenario in {"reflected", "literal"}:
        field = {"example": "test-cloud-key"} if scenario == "reflected" else {"api_key": "unrelated"}
        cloud.body = json.dumps({"workflow": {"specification": {**deployment[2], **field}}}).encode()
    elif scenario == "truncated":
        cloud.length = len(cloud.body) + 1
    elif scenario == "oversize":
        cloud.body += b" " * (1024 * 1024)
    else:
        cloud.body = b"not JSON"
    with pytest.raises(RuntimeError) as error:
        startup._download(startup.validate_config(deployment[0]))
    assert len(cloud.requests) == 1
    assert "test-cloud-key" not in str(error.value)
