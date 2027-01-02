"""Validation and lifecycle tests for examples/13-webrtc-intercom/app_wrapper."""
from __future__ import annotations

import importlib.util
import json
import os
import stat
import sys
import textwrap
from pathlib import Path

import pytest

from market.appmgr.installer import _set_extracted_modes
from market.appmgr.manifest import validate_manifest

WRAPPER_DIR = Path(__file__).resolve().parent


def _load_wrapper_module():
    spec = importlib.util.spec_from_file_location("webrtc_intercom_wrapper_app", WRAPPER_DIR / "app.py")
    mod = importlib.util.module_from_spec(spec)
    assert spec and spec.loader
    spec.loader.exec_module(mod)
    return mod


def test_manifest_v2_valid_and_id_matches_app():
    manifest = json.loads((WRAPPER_DIR / "manifest.json").read_text(encoding="utf-8"))
    assert validate_manifest(manifest, allow_v1=False) == 2

    mod = _load_wrapper_module()
    assert mod.WebRTCIntercomApp.id == manifest["id"]


def test_installer_preserves_execute_bit_on_root_run(tmp_path):
    # Mirror App Center package layout: manifest.json, app.py, and root `run`.
    (tmp_path / "manifest.json").write_text(
        (WRAPPER_DIR / "manifest.json").read_text(encoding="utf-8"), encoding="utf-8"
    )
    (tmp_path / "app.py").write_text((WRAPPER_DIR / "app.py").read_text(encoding="utf-8"), encoding="utf-8")
    run_bin = tmp_path / "run"
    run_bin.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
    os.chmod(run_bin, 0o600)

    _set_extracted_modes(str(tmp_path))

    assert stat.S_IMODE(os.stat(run_bin).st_mode) == 0o755
    assert stat.S_IMODE(os.stat(tmp_path / "app.py").st_mode) == 0o755


def test_prepare_runtime_ready_handshake_and_empty_ai_ws_override(tmp_path, monkeypatch):
    mod = _load_wrapper_module()
    app_dir = tmp_path / "pkg"
    app_dir.mkdir()
    (app_dir / "manifest.json").write_text(
        (WRAPPER_DIR / "manifest.json").read_text(encoding="utf-8"), encoding="utf-8"
    )

    # Stub executable staged as package-root `run` that verifies argv/env and writes readiness JSON.
    args_dump = tmp_path / "args.json"
    stub = app_dir / "run"
    stub.write_text(
        textwrap.dedent(
            f"""\
            #!{sys.executable}
            import json, os, signal, sys, time
            argv = sys.argv[1:]
            ready_fd = int(argv[argv.index("--ready-fd") + 1])
            with open({str(args_dump)!r}, "w", encoding="utf-8") as fh:
                json.dump({{"argv": argv, "token": os.environ.get("WEBRTC_AUTH_TOKEN", "")}}, fh)
            os.write(ready_fd, (json.dumps({{"pid": os.getpid(), "addr": "127.0.0.1:18095"}}) + "\\n").encode())
            os.close(ready_fd)
            signal.signal(signal.SIGTERM, lambda *_: sys.exit(0))
            while True:
                time.sleep(0.1)
            """
        ),
        encoding="utf-8",
    )
    _set_extracted_modes(str(app_dir))

    appdata = tmp_path / "appdata"
    cfg_dir = appdata / "webrtc-intercom-demo"
    cfg_dir.mkdir(parents=True)
    # Explicit empty string must disable AI bridge instead of falling back to default.
    (cfg_dir / "webrtc.json").write_text(
        json.dumps({"ai_ws_url": "", "auth_token": "tok-123"}), encoding="utf-8"
    )
    monkeypatch.setenv("APPMGR_APPDATA_DIR", str(appdata))

    app = mod.WebRTCIntercomApp()
    app.setup({})
    app._app_dir = str(app_dir)
    app._data_dir = str(cfg_dir)
    app._extra = app._load_extra_config()

    app.prepare_runtime()
    try:
        assert app._bound_addr == "127.0.0.1:18095"
        captured = json.loads(args_dump.read_text(encoding="utf-8"))
        idx = captured["argv"].index("--ai-ws-url")
        assert captured["argv"][idx + 1] == ""
        assert captured["token"] == "tok-123"
        assert "tok-123" not in captured["argv"]
    finally:
        app.finish()
        assert app._proc is None


def test_malformed_webrtc_json_raises_without_leaking_secret(tmp_path, monkeypatch):
    mod = _load_wrapper_module()
    appdata = tmp_path / "appdata"
    cfg_dir = appdata / "webrtc-intercom-demo"
    cfg_dir.mkdir(parents=True)
    (cfg_dir / "webrtc.json").write_text('{"auth_token": "super-secret-leak"', encoding="utf-8")
    monkeypatch.setenv("APPMGR_APPDATA_DIR", str(appdata))

    app = mod.WebRTCIntercomApp()
    with pytest.raises(ValueError) as exc_info:
        app.setup({})
    assert "super-secret-leak" not in str(exc_info.value)


def test_finish_always_calls_super_finish(monkeypatch):
    mod = _load_wrapper_module()
    app = mod.WebRTCIntercomApp()
    app.setup({})
    called = []
    monkeypatch.setattr(mod.App, "finish", lambda self: called.append(True))

    class BrokenProc:
        def poll(self):
            return None

        def send_signal(self, _sig):
            raise OSError("boom")

    app._proc = BrokenProc()
    app.finish()
    assert called == [True]


def test_explicit_empty_credentials_strip_inherited_env(tmp_path, monkeypatch):
    mod = _load_wrapper_module()
    app_dir = tmp_path / "pkg"
    app_dir.mkdir()
    (app_dir / "manifest.json").write_text(
        (WRAPPER_DIR / "manifest.json").read_text(encoding="utf-8"), encoding="utf-8"
    )
    stub = app_dir / "run"
    stub.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
    os.chmod(stub, 0o755)

    appdata = tmp_path / "appdata"
    cfg_dir = appdata / "webrtc-intercom-demo"
    cfg_dir.mkdir(parents=True)
    (cfg_dir / "webrtc.json").write_text(
        json.dumps({"auth_token": "", "turn_credential": ""}), encoding="utf-8"
    )
    monkeypatch.setenv("APPMGR_APPDATA_DIR", str(appdata))
    monkeypatch.setenv("WEBRTC_AUTH_TOKEN", "inherited-secret")
    monkeypatch.setenv("WEBRTC_TURN_CREDENTIAL", "inherited-turn")

    app = mod.WebRTCIntercomApp()
    app.setup({"auth_token": "schema-secret", "turn_credential": "schema-turn"})
    app._app_dir = str(app_dir)
    app._data_dir = str(cfg_dir)
    app._extra = app._load_extra_config()

    _, env = app._build_command(ready_fd=5)
    assert "WEBRTC_AUTH_TOKEN" not in env
    assert "WEBRTC_TURN_CREDENTIAL" not in env
