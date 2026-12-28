"""Start only the selected Roboflow Workflow, including on older firmware."""

import http.client
import json
import re
import ssl
from contextlib import closing
from urllib.parse import urlencode


ACTIVE_ID = "rf_cloud_active"
_MAX_RESPONSE = 1024 * 1024


def validate_config(config):
    values = dict(config)
    key = values.get("roboflow_api_key", "")
    if not isinstance(key, str) or not re.fullmatch(r"[!-~]{1,512}", key.strip(" ")):
        raise ValueError("A valid Roboflow API key is required")
    values["roboflow_api_key"] = key = key.strip(" ")
    token = values.get("api_token", "")
    if not isinstance(token, str) or key == token.strip():
        raise ValueError("The local access token and Roboflow API key must differ")
    for field in ("roboflow_workspace", "roboflow_workflow_id", "roboflow_workflow_version"):
        value = values.get(field, "")
        if not isinstance(value, str):
            raise ValueError(f"Missing or invalid {field}")
        values[field] = value = value.strip()
        if field == "roboflow_workflow_version" and value == "":
            continue
        if not re.fullmatch(r"[A-Za-z0-9_-]{1,128}", value) or value in (key, token.strip()):
            raise ValueError(f"Missing or invalid {field}")
    draft = values.get("roboflow_draft", False)
    if type(draft) is not bool or (draft and values.get("roboflow_workflow_version")):
        raise ValueError("Draft mode requires an empty Workflow version ID")
    return values


def _check_credentials(value, secrets):
    # Inspect decoded strings as well as property names. A Workflow may refer
    # to a credential input but must not persist a literal credential.
    if isinstance(value, str):
        value.encode("utf-8")
        if any(secret in value for secret in secrets):
            raise ValueError
    elif isinstance(value, list):
        for item in value:
            _check_credentials(item, secrets)
    elif isinstance(value, dict):
        for name, item in value.items():
            if (name.lower().replace("_", "") in {"apikey", "roboflowapikey", "apitoken", "authorization"}
                    and item and not (isinstance(item, str) and item.startswith("$inputs."))):
                raise ValueError
            _check_credentials(name, secrets)
            _check_credentials(item, secrets)


def _download(config):
    """Old firmware has no AppMgr downloader. Never follow redirects or use a cache."""
    import certifi

    key = config["roboflow_api_key"]
    identifier = config["roboflow_workflow_id"]
    path = f"/{config['roboflow_workspace']}/workflows/{identifier}"
    if config.get("roboflow_draft"):
        path += "?draft=true"
    elif config.get("roboflow_workflow_version"):
        path += "?" + urlencode({"workflow_version": config["roboflow_workflow_version"]})
    try:
        context = ssl.create_default_context(cafile=certifi.where())
        with closing(http.client.HTTPSConnection("api.roboflow.com", timeout=10, context=context)) as conn:
            conn.request("GET", path, headers={"Authorization": "Bearer " + key, "Accept": "application/json"})
            response = conn.getresponse()
            if response.status != 200:
                raise RuntimeError(f"Roboflow Workflow download failed (HTTP {response.status})")
            length = response.length
            if length is not None and length > _MAX_RESPONSE:
                raise ValueError
            raw = response.read(_MAX_RESPONSE + 1)
            if len(raw) > _MAX_RESPONSE or (length is not None and length != len(raw)):
                raise ValueError
        payload = json.loads(raw)
        if not isinstance(payload, dict) or payload.get("status", "ok") != "ok":
            raise ValueError
        workflow = payload.get("workflow")
        if not isinstance(workflow, dict):
            raise ValueError
        # Only config carries the requested version. lastVersionConfig may
        # refer to another publication.
        data = workflow.get("config", workflow)
        if isinstance(data, str):
            data = json.loads(data)
        if not isinstance(data, dict):
            raise ValueError
        spec = data.get("specification", data if "config" in workflow else None)
        _check_credentials(spec, {key, config.get("api_token", "").strip()} - {""})
        return {
            "id": ACTIVE_ID, "name": identifier,
            "config": json.dumps({"specification": spec}, ensure_ascii=False, allow_nan=False, separators=(",", ":")),
        }
    except (OSError, http.client.HTTPException):
        raise RuntimeError("Cannot connect to Roboflow to download the Workflow") from None
    except (ValueError, RecursionError):
        raise RuntimeError("Invalid Roboflow Workflow download") from None


def prepare_snapshot(config, storage_root):
    """Require a fresh download before model registration or HTTP startup."""
    from inference.edge.deployment import select_single_image_input
    from inference.edge.storage import WorkflowStore, workflow_specification

    try:
        import appmgr.workflow_download
    except ModuleNotFoundError as exc:
        if exc.name != "appmgr.workflow_download":
            raise
        managed = False
    else:
        managed = True

    store = WorkflowStore(storage_root / "workflows")
    if managed:
        if config.get("workflow_id") != ACTIVE_ID:
            raise RuntimeError("AppMgr has not prepared the selected Workflow")
        document = store.get(ACTIVE_ID)["data"]["config"]
    else:
        # Even if a previous snapshot exists, a failed refresh must abort.
        document = _download(config)

    spec = workflow_specification(document)
    for field in ("inputs", "steps", "outputs"):
        items = spec.get(field, [] if field == "outputs" else None)
        if not isinstance(items, list) or not all(isinstance(item, dict) for item in items):
            raise RuntimeError("Invalid downloaded Workflow definition")
    if not select_single_image_input(spec).strip():
        raise RuntimeError("Invalid downloaded Workflow definition")
    if (len(spec["steps"]) > config.get("max_workflow_steps", 128)
            or spec.get("dynamic_blocks_definitions")
            or any(not isinstance(step.get("type"), str) or not step["type"].strip()
                   for step in spec["steps"])):
        raise RuntimeError("Unsupported downloaded Workflow steps")
    if not managed:
        store.save(ACTIVE_ID, document)


def disable_editor(application):
    """Remove Builder and legacy UI routes from the pinned engine and its API schema."""
    from fastapi.responses import FileResponse
    from inference.edge.browser import STATIC

    # Discard browser credentials restored by the older engine, including
    # existing /ui/runtime/<grant> proxies. Device API tokens still work.
    access = application.state.browser_access
    access.sessions.clear()
    access.grants.clear()
    application.router.routes[:] = [
        route for route in application.router.routes
        if route.path not in {"/", "/legacy", "/build"}
        and not route.path.startswith("/ui/")
        and (not route.path.startswith("/build/") or route.path == "/build/api/models")
    ]

    # /device is a bookmark that opens App Center results. Do not remount the
    # entire static directory, which includes the standalone editor.
    @application.get("/ui/assets/device.js", include_in_schema=False)
    async def device_script():
        return FileResponse(STATIC / "device.js")
