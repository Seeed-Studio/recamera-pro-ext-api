"""Prepare a cloud workflow for one supervised launch, before allocating devices.

Only the coordinator (under the mutation gate) publishes a snapshot. A download
worker can complete after stop, uninstall or reconfiguration without making any
filesystem changes. Admission retries for one generation share that download.
"""
from __future__ import annotations

import hashlib
import json
import threading
import time

from . import config, state, workflow_download as cloud, workflow_ui

APP_ID = "inference-rv1126b"
TIMEOUT = 30


def enabled(manifest, app_id):
    return app_id == APP_ID and workflow_ui.supported(manifest)


def config_error(values):
    try:
        cloud.validate_config(values)
    except cloud.DownloadError as exc:
        return exc.code
    return None


def config_manifest(manifest, app_id):
    """Expose cloud fields to the installed 0.3.12 package without editing it."""
    if not enabled(manifest, app_id) or "roboflow_workspace" in config.schema_specs(manifest):
        return manifest
    schema = manifest.get("config_schema") or {}
    fields = [
        ("roboflow_api_key", "password", "Roboflow API Key (required)", "Roboflow API Key（必填）"),
        ("roboflow_workspace", "string", "Workspace ID (required)", "工作空间 ID（必填）"),
        ("roboflow_workflow_id", "string", "Workflow ID (required)", "工作流 ID（必填）"),
        ("roboflow_workflow_version", "string", "Published version ID", "已发布版本 ID"),
        ("roboflow_draft", "boolean", "Use draft", "使用草稿"),
    ]
    items = [{"key": k, "type": t, "title": title, "title_zh": zh, "apply": "restart",
              "default": False if t == "boolean" else ""} for k, t, title, zh in fields]
    groups = []
    for group in schema.get("groups", []):
        kept = []
        for field in group.get("items", []):
            if field.get("key") in ("roboflow_api_key", "workflow_id"):
                continue
            if field.get("key") in ("host", "api_token"):
                field = {k: v for k, v in field.items() if k not in ("help", "help_zh")}
            kept.append(field)
        if group.get("key") == "workflow":
            items.extend(kept)
        else:
            groups.append({**group, "items": kept})
    groups.insert(0, {"key": "workflow", "title": "Workflow deployment",
                      "title_zh": "工作流部署", "items": items})
    return {**manifest, "config_schema": {**schema, "groups": groups}}


def _dependency(error, retryable=False):
    return {"available": False, "socket": "workflow-download",
            "error": "workflow_download:" + error, "retryable": retryable}


def _identity(record):
    return record.get("instance_id"), record.get("generation")


class _Request:
    def __init__(self, record, values, app_id=None):
        self.app_id = app_id
        self.identity = _identity(record)
        self.fingerprint = _fingerprint(values)
        self.done = threading.Event()
        self.deadline = time.monotonic() + TIMEOUT
        self.document = self.error = None
        self.saved = False
        threading.Thread(target=self._download, args=(values,),
                         name="workflow-download", daemon=True).start()

    def _download(self, values):
        try:
            self.document = cloud.prepare_document(values, app_id=self.app_id)
        except cloud.DownloadError as exc:
            self.error = exc.code
        except Exception:
            # Never serialize an HTTP exception, the workflow or a credential.
            self.error = "cloud_unavailable"
        finally:
            # Boot restoration may first poll again after a late reply arrived.
            if time.monotonic() >= self.deadline:
                self.document = None
                self.error = "cloud_unavailable"
            self.done.set()


def _fingerprint(values):
    # The internal deployment selector and generated LAN token can be written
    # during this launch. Neither selects the remote definition.
    source = {k: v for k, v in values.items() if k not in ("workflow_id", "api_token")}
    return hashlib.sha256(json.dumps(source, sort_keys=True).encode()).digest()


class Startup:
    """Single installed Inference app, max one active generation."""
    def __init__(self):
        self.request = None

    def wait(self, result):
        request = self.request
        if request and request.identity == _identity(result):
            request.done.wait(max(0, request.deadline - time.monotonic()))

    def probe(self, app_id, manifest):
        if not enabled(manifest, app_id):
            return None
        try:
            record = state.get_app(app_id) or {}
            values = config.effective_values(manifest, app_id)
            cloud.validate_config(values)
            request = self.request
            if (request is None or request.identity != _identity(record)
                    or request.fingerprint != _fingerprint(values)):
                request = self.request = _Request(record, values, app_id=app_id)
            if not request.done.is_set():
                if time.monotonic() >= request.deadline:
                    return _dependency("cloud_unavailable")
                return _dependency("downloading", retryable=True)
            if request.error:
                return _dependency(request.error)
            if not request.saved:
                cloud.save_document(app_id, request.document)
                if values.get("workflow_id") != cloud.ACTIVE_ID:
                    config.write_user_config(app_id, {"workflow_id": cloud.ACTIVE_ID})
                request.saved = True
                request.document = None
        except cloud.DownloadError as exc:
            return _dependency(exc.code)
        except (ValueError, TypeError, RuntimeError, OSError):
            return _dependency("storage_unavailable")
        return None
