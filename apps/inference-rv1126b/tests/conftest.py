import hashlib
import json
from pathlib import Path

import pytest


@pytest.fixture
def deployment(tmp_path):
    """An AppMgr-prepared snapshot requiring no external model."""
    root = tmp_path / "appdata" / "inference-rv1126b"
    active = "rf_cloud_active"
    config = {
        "roboflow_api_key": "test-cloud-key",
        "roboflow_workspace": "test-workspace",
        "roboflow_workflow_id": "camera-test",
        "workflow_id": active,
    }
    spec = {
        "version": "1.0",
        "inputs": [{"type": "WorkflowImage", "name": "image"}],
        "steps": [],
        "outputs": [{"type": "JsonField", "name": "view", "selector": "$inputs.image"}],
    }
    (root / "workflows").mkdir(parents=True)
    snapshot = root / "workflows" / (hashlib.sha256(active.encode()).hexdigest() + ".json")
    snapshot.write_text(json.dumps({
        "id": active, "name": "Example", "config": json.dumps({"specification": spec}),
    }))
    return config, snapshot, spec


@pytest.fixture
def startup(monkeypatch):
    monkeypatch.syspath_prepend(str(Path(__file__).resolve().parents[1]))
    import workflow_startup

    return workflow_startup
