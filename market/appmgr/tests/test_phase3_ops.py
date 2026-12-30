"""Tests for Phase 3 operational APIs:

  * SSE live log stream (/api/app-center/v1/apps/<id>/logs/stream) + rotation
  * Storage accounting (/api/app-center/v1/storage and /apps/<id>/storage)
  * AppData backup export/import + security hardening (zip-slip, app_id mismatch)
  * Content-addressed shared asset pool (ingest dedup, ref-counted release, GC)
"""
from __future__ import annotations

import hashlib
import http.client
import io
import json
import os
import sys
import tarfile
import threading
import time

import pytest

ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
sys.path.insert(0, ROOT)

from appmgr import appdata_backup, paths, server, shared_pool  # noqa: E402


@pytest.fixture
def layout(tmp_path, monkeypatch):
    apps = tmp_path / "apps"
    appmgr = tmp_path / "appmgr"
    appdata = tmp_path / "appdata"
    venvs = tmp_path / "venvs"
    pool = tmp_path / "pool"
    for d in (apps, appmgr, appdata, venvs):
        d.mkdir()
    monkeypatch.setattr(paths, "APPS_DIR", str(apps))
    monkeypatch.setattr(paths, "APPMGR_DIR", str(appmgr))
    monkeypatch.setattr(paths, "APPDATA_DIR", str(appdata))
    monkeypatch.setattr(paths, "VENVS_DIR", str(venvs))
    monkeypatch.setattr(paths, "STATE_FILE", str(apps / "state.json"))
    monkeypatch.setenv("APPMGR_POOL_DIR", str(pool))
    if server._operation_manager_instance is not None:
        server._operation_manager_instance.close()
    monkeypatch.setattr(server, "_operation_manager_instance", None)
    monkeypatch.setattr(server, "_operation_manager_layout", None)
    yield tmp_path
    if server._operation_manager_instance is not None:
        server._operation_manager_instance.close()
        server._operation_manager_instance = None


def test_storage_accounting_and_appdata_export_import_roundtrip(layout):
    app_dir = layout / "apps" / "demo-app"
    prev_dir = layout / "apps" / "demo-app.prev"
    venv_dir = layout / "venvs" / "demo-app"
    data_dir = layout / "appdata" / "demo-app"
    other_dir = layout / "apps" / "other-app"
    for d in (app_dir, prev_dir, venv_dir, data_dir, other_dir):
        d.mkdir()
    (app_dir / "app.py").write_bytes(b"a" * 100)
    (prev_dir / "app.py").write_bytes(b"b" * 50)
    (venv_dir / "lib.bin").write_bytes(b"c" * 200)
    (data_dir / "config.json").write_text(json.dumps({"threshold": 0.42}))
    (data_dir / "gallery").mkdir()
    (data_dir / "gallery" / "alice.bin").write_bytes(b"face-vec-123")

    usage = server.do_v1_storage("demo-app")
    assert usage["app_bytes"] == 100
    assert usage["prev_bytes"] == 50
    assert usage["venv_bytes"] == 200
    assert usage["appdata_bytes"] > 12
    assert usage["total_bytes"] == (
        usage["app_bytes"] + usage["prev_bytes"] + usage["venv_bytes"] + usage["appdata_bytes"]
    )

    summary = server.do_v1_storage()
    assert len(summary["apps"]) == 2
    assert summary["disk"]["total_bytes"] > 0

    # Export archive
    archive = server.do_v1_appdata_export("demo-app")
    assert len(archive) > 0

    # Importing into a DIFFERENT app_id is refused
    with pytest.raises(appdata_backup.AppDataBackupError) as mismatch:
        server.do_v1_appdata_import("other-app", archive)
    assert mismatch.value.code == "app_id_mismatch"

    # Mutate live appdata then restore from archive
    (data_dir / "config.json").write_text(json.dumps({"threshold": 0.99}))
    (data_dir / "gallery" / "alice.bin").unlink()

    restored = server.do_v1_appdata_import("demo-app", archive)
    assert restored["restored"] is True
    assert restored["file_count"] == 2
    assert json.loads((data_dir / "config.json").read_text()) == {"threshold": 0.42}
    assert (data_dir / "gallery" / "alice.bin").read_bytes() == b"face-vec-123"


def test_appdata_import_rejects_zip_slip_and_symlinks(layout):
    (layout / "apps" / "demo-app").mkdir()

    # Path traversal archive
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w:gz") as tar:
        ti = tarfile.TarInfo("../escape.txt")
        ti.size = 3
        tar.addfile(ti, io.BytesIO(b"bad"))
    with pytest.raises(appdata_backup.AppDataBackupError) as exc:
        appdata_backup.import_appdata_archive("demo-app", buf.getvalue())
    assert exc.value.code == "unsafe_archive"

    # Symlink archive
    buf2 = io.BytesIO()
    with tarfile.open(fileobj=buf2, mode="w:gz") as tar:
        si = tarfile.TarInfo("evil_link")
        si.type = tarfile.SYMTYPE
        si.linkname = "/etc/shadow"
        tar.addfile(si)
    with pytest.raises(appdata_backup.AppDataBackupError) as exc2:
        appdata_backup.import_appdata_archive("demo-app", buf2.getvalue())
    assert exc2.value.code == "unsafe_archive"


def test_shared_pool_deduplicates_tracks_owners_and_gcs_unreferenced_blobs(layout):
    src = layout / "model.rknn"
    blob_bytes = b"rknn-weights-content" * 100
    src.write_bytes(blob_bytes)
    digest = hashlib.sha256(blob_bytes).hexdigest()

    first = shared_pool.ingest(str(src), digest, owner_app_id="app-a", kind="rknn", filename="model.rknn")
    assert first["deduplicated"] is False
    assert first["owners"] == ["app-a"]
    assert shared_pool.resolve(digest) == first["path"]

    second = shared_pool.ingest(str(src), digest, owner_app_id="app-b", kind="rknn", filename="model.rknn")
    assert second["deduplicated"] is True
    assert second["owners"] == ["app-a", "app-b"]

    st = server.do_v1_pool_stats()
    assert st["blob_count"] == 1
    assert st["referenced_blobs"] == 1
    assert st["reclaimable_bytes"] == 0

    # Release one owner -> still referenced, GC keeps blob
    shared_pool.release_owner("app-a")
    gc1 = server.do_v1_pool_gc()
    assert gc1["removed_blobs"] == 0
    assert gc1["blob_count"] == 1

    # Release second owner -> GC reclaims blob
    shared_pool.release_owner("app-b")
    st2 = server.do_v1_pool_stats()
    assert st2["unreferenced_blobs"] == 1
    assert st2["reclaimable_bytes"] == len(blob_bytes)

    gc2 = server.do_v1_pool_gc()
    assert gc2["removed_blobs"] == 1
    assert gc2["reclaimed_bytes"] == len(blob_bytes)
    assert gc2["blob_count"] == 0
    assert shared_pool.resolve(digest) is None


def test_sse_live_log_stream_sends_snapshot_and_appended_lines(layout):
    app_dir = layout / "apps" / "demo-app"
    log_dir = app_dir / "logs"
    log_dir.mkdir(parents=True)
    log_file = log_dir / "app.log"
    log_file.write_text("boot line 1\nboot line 2\n")

    httpd = server._AppHTTPServer(("127.0.0.1", 0), server._Handler)
    thread = threading.Thread(target=httpd.serve_forever, daemon=True)
    thread.start()
    try:
        conn = http.client.HTTPConnection("127.0.0.1", httpd.server_port, timeout=5)
        try:
            conn.request("GET", "/api/app-center/v1/apps/demo-app/logs/stream?tail=50")
            resp = conn.getresponse()
            assert resp.status == 200
            assert "text/event-stream" in resp.getheader("Content-Type", "")

            # Read snapshot event
            ev_line = resp.readline().decode("utf-8").strip()
            data_line = resp.readline().decode("utf-8").strip()
            resp.readline()
            assert ev_line == "event: snapshot"
            snap = json.loads(data_line.removeprefix("data: "))
            assert snap["lines"] == ["boot line 1", "boot line 2"]

            # Append live line and read streamed append event
            with open(log_file, "a", encoding="utf-8") as f:
                f.write("live line 3\n")
                f.flush()

            deadline = time.monotonic() + 3.0
            got_live = False
            while time.monotonic() < deadline:
                line = resp.readline().decode("utf-8").strip()
                if line.startswith("data: "):
                    payload = json.loads(line.removeprefix("data: "))
                    if "live line 3" in payload.get("lines", []):
                        got_live = True
                        break
            assert got_live
        finally:
            conn.close()
    finally:
        server._service_stopping = True
        httpd.shutdown()
        httpd.server_close()
        server._service_stopping = False
