"""Offline unit tests for extended `CgiControl` endpoints and error/secret safety."""
from __future__ import annotations

import json
import logging

import pytest

from kit.adapters.cgi_control import CgiControl
from kit.errors import DeviceControlError, InputValidationError, TransportError


class _StubHttp:
    """Deterministic stub for CgiControl._do_http."""

    def __init__(self, responses):
        self.responses = list(responses)
        self.calls: list[dict] = []

    def __call__(self, tls, port, method, target, body, headers):
        self.calls.append({
            "tls": tls,
            "port": port,
            "method": method,
            "target": target,
            "body": json.loads(body.decode("utf-8")) if body else None,
            "headers": dict(headers),
        })
        nxt = self.responses.pop(0)
        if isinstance(nxt, BaseException):
            raise nxt
        return nxt


def _ok_json(payload):
    return (200, json.dumps(payload).encode("utf-8"), None)


def test_system_endpoints(monkeypatch):
    ctl = CgiControl()
    stub = _StubHttp([
        _ok_json({"sSerialNumber": "SN123", "sFirmwareVersion": "1.3.4"}),
        _ok_json({"iCpuUsage": 25, "iNpuUsage": 10}),
        _ok_json({"code": 0, "message": "success"}),
    ])
    monkeypatch.setattr(ctl, "_do_http", stub)

    assert ctl.get_device_info()["sSerialNumber"] == "SN123"
    assert ctl.get_resource_info()["iCpuUsage"] == 25
    assert ctl.reboot()["code"] == 0

    assert [(c["method"], c["target"]) for c in stub.calls] == [
        ("GET", "/cgi-bin/entry.cgi/system/device-info"),
        ("GET", "/cgi-bin/entry.cgi/system/resource-info"),
        ("POST", "/cgi-bin/entry.cgi/system/reboot"),
    ]


def test_network_and_wifi_endpoints(monkeypatch):
    ctl = CgiControl()
    stub = _StubHttp([
        _ok_json({"sIpAddress": "192.168.1.10"}),
        _ok_json({"sIpAddress": "192.168.1.20"}),
        _ok_json({"iPower": 1, "sSsid": "LabWiFi"}),
        _ok_json({"code": 0, "message": "success"}),
        _ok_json([{"sSsid": "LabWiFi", "iRssi": -45}]),
        _ok_json({"list": [{"sSsid": "Guest", "iRssi": -70}]}),
        _ok_json({"code": 0, "status": 0, "message": ""}),
        _ok_json({"bInternet": True}),
        _ok_json({"bInternet": True}),
    ])
    monkeypatch.setattr(ctl, "_do_http", stub)

    assert ctl.get_lan_info()["sIpAddress"] == "192.168.1.10"
    assert ctl.get_wlan_info()["sIpAddress"] == "192.168.1.20"
    assert ctl.get_wifi_status()["iPower"] == 1
    assert ctl.set_wifi_power(True)["code"] == 0
    assert ctl.scan_wifi() == [{"sSsid": "LabWiFi", "iRssi": -45}]
    assert ctl.scan_wifi() == [{"sSsid": "Guest", "iRssi": -70}]
    assert ctl.connect_wifi("LabWiFi", "super-secret-pass", bssid="aa:bb:cc:dd:ee:ff")["code"] == 0
    assert ctl.check_internet()["bInternet"] is True
    assert ctl.check_internet(refresh=True)["bInternet"] is True

    assert [(c["method"], c["target"], c["body"]) for c in stub.calls] == [
        ("GET", "/cgi-bin/entry.cgi/network/lan", None),
        ("GET", "/cgi-bin/entry.cgi/network/wlan", None),
        ("GET", "/cgi-bin/entry.cgi/network/wifi-status", None),
        ("POST", "/cgi-bin/entry.cgi/network/wifi-status?power=on", None),
        ("GET", "/cgi-bin/entry.cgi/network/wifi-list", None),
        ("GET", "/cgi-bin/entry.cgi/network/wifi-list", None),
        ("POST", "/cgi-bin/entry.cgi/network/wifi", {
            "sSsid": "LabWiFi",
            "sPassword": "super-secret-pass",
            "sBssid": "aa:bb:cc:dd:ee:ff",
        }),
        ("GET", "/cgi-bin/entry.cgi/network/wifi-internet?refresh=0", None),
        ("GET", "/cgi-bin/entry.cgi/network/wifi-internet?refresh=1", None),
    ]


def test_audio_enhance_and_capture_endpoints(monkeypatch):
    ctl = CgiControl()
    stub = _StubHttp([
        _ok_json({"bEnable": 0, "sCardName": "ai_main"}),
        _ok_json({"bEnable": 1, "sCardName": "ai_main"}),
        _ok_json({"bEnable": 0, "iEnable": 1}),
        _ok_json({"iEnable": 1}),
        _ok_json({"iEnable": 0}),
        _ok_json({"iEnable": True}),
        _ok_json({"iEnable": -1}),
        _ok_json({"iEnable": 2}),
        _ok_json({"iEnable": None}),
        _ok_json({"iEnable": "1"}),
        _ok_json({"code": 0, "message": "success"}),
        _ok_json({"code": 0, "message": "success"}),
        _ok_json({"code": 0, "dCapture": {"sID": "cap-1", "sStatus": "RUNNING"}}),
        _ok_json({"bReadyToStartNew": True, "dLastCapture": {"sID": "cap-1"}}),
    ])
    monkeypatch.setattr(ctl, "_do_http", stub)

    assert ctl.get_audio_enhance() == {"bEnable": 0, "sCardName": "ai_main"}
    assert ctl.get_audio_enhance() == {"bEnable": 1, "sCardName": "ai_main"}
    # Prefers bEnable when both keys exist; backfills bEnable only for valid 0/1/bool iEnable.
    assert ctl.get_audio_enhance()["bEnable"] == 0
    assert ctl.get_audio_enhance() == {"iEnable": 1, "bEnable": 1}
    assert ctl.get_audio_enhance() == {"iEnable": 0, "bEnable": 0}
    assert ctl.get_audio_enhance() == {"iEnable": True, "bEnable": 1}
    assert ctl.get_audio_enhance() == {"iEnable": -1}
    assert ctl.get_audio_enhance() == {"iEnable": 2}
    assert ctl.get_audio_enhance() == {"iEnable": None}
    assert ctl.get_audio_enhance() == {"iEnable": "1"}
    assert ctl.set_audio_enhance(True)["code"] == 0
    assert ctl.set_audio_enhance(False)["code"] == 0
    cap = ctl.trigger_capture(
        output="/mnt/rc_mmcblk0p8/DCIM", format="mp4", video_length_seconds=10
    )
    assert cap["dCapture"]["sID"] == "cap-1"
    assert ctl.get_capture_status()["bReadyToStartNew"] is True

    assert [(c["method"], c["target"], c["body"]) for c in stub.calls] == [
        ("GET", "/cgi-bin/entry.cgi/audio/enhance", None),
        ("GET", "/cgi-bin/entry.cgi/audio/enhance", None),
        ("GET", "/cgi-bin/entry.cgi/audio/enhance", None),
        ("GET", "/cgi-bin/entry.cgi/audio/enhance", None),
        ("GET", "/cgi-bin/entry.cgi/audio/enhance", None),
        ("GET", "/cgi-bin/entry.cgi/audio/enhance", None),
        ("GET", "/cgi-bin/entry.cgi/audio/enhance", None),
        ("GET", "/cgi-bin/entry.cgi/audio/enhance", None),
        ("GET", "/cgi-bin/entry.cgi/audio/enhance", None),
        ("GET", "/cgi-bin/entry.cgi/audio/enhance", None),
        ("POST", "/cgi-bin/entry.cgi/audio/enhance", {"bEnable": 1}),
        ("POST", "/cgi-bin/entry.cgi/audio/enhance", {"bEnable": 0}),
        ("POST", "/cgi-bin/entry.cgi/record/capture/start", {
            "sFormat": "MP4",
            "sOutput": "/mnt/rc_mmcblk0p8/DCIM",
            "iVideoLengthSeconds": 10,
        }),
        ("GET", "/cgi-bin/entry.cgi/record/capture/status", None),
    ]


def test_connect_wifi_redacts_secrets_in_errors_and_logs(monkeypatch, caplog):
    ctl = CgiControl()
    secret = "MyUltraSecretWifiPass!2026"
    stub = _StubHttp([
        (400, f'{{"error":"bad password {secret}"}}'.encode("utf-8"), None),
        _ok_json({"code": 5001, "message": f"auth failed for {secret}"}),
    ])
    monkeypatch.setattr(ctl, "_do_http", stub)

    with caplog.at_level(logging.ERROR, logger="recamera.control.cgi"):
        with pytest.raises(TransportError) as err_http:
            ctl.connect_wifi("CorpNet", secret)
        with pytest.raises(DeviceControlError) as err_api:
            ctl.connect_wifi("CorpNet", secret)

    assert len(caplog.records) >= 2  # positive log capture before redaction checks
    assert secret not in str(err_http.value)
    assert secret not in str(err_http.value.details)
    assert secret not in str(err_api.value)
    assert secret not in str(err_api.value.details)
    for rec in caplog.records:
        assert secret not in rec.getMessage()


def test_non_2xx_and_unexpected_json_envelopes_raise_typed_errors(monkeypatch, caplog):
    """Covers HTTP 5xx, non-JSON, primitive JSON, malformed codes (null/false/0.0), and unexpected lists."""
    ctl = CgiControl()
    stub = _StubHttp([
        (503, b"service down", None),
        (200, b"not-json", None),
        (200, b"123", None),
        (200, b'{"code": false, "message": "weird"}', None),
        (200, b'{"code": null, "message": "null code"}', None),
        (200, b'{"code": 0.0, "message": "float code"}', None),
        (200, b'[{"unexpected": "list"}]', None),  # get_device_info does not allow list
        (200, b'{"unexpected": "object"}', None),  # scan_wifi expects list
        (401, b'{"token":"secret-jwt-value"}', None),
    ])
    monkeypatch.setattr(ctl, "_do_http", stub)

    with caplog.at_level(logging.ERROR, logger="recamera.control.cgi"):
        with pytest.raises(TransportError) as e503:
            ctl.get_device_info()
        assert e503.value.retryable is True and e503.value.code == "http_error"

        with pytest.raises(TransportError) as e_non_json:
            ctl.get_device_info()
        assert e_non_json.value.code == "invalid_response"

        with pytest.raises(TransportError) as e_prim:
            ctl.get_device_info()
        assert e_prim.value.code == "invalid_response"

        for _ in range(3):  # code=false, code=null, code=0.0
            with pytest.raises(DeviceControlError):
                ctl.get_device_info()

        with pytest.raises(TransportError) as e_list:
            ctl.get_device_info()
        assert e_list.value.code == "invalid_response"

        with pytest.raises(TransportError) as e_scan:
            ctl.scan_wifi()
        assert e_scan.value.code == "invalid_response"

        with pytest.raises(TransportError) as e_tok:
            ctl._request("GET", "/system/device-info?token=secret-query-tok")
        assert "secret-jwt-value" not in str(e_tok.value)
        assert "secret-query-tok" not in str(e_tok.value)
        assert "secret-query-tok" not in str(e_tok.value.details)

    assert len(caplog.records) >= 5
    for rec in caplog.records:
        assert "secret-jwt-value" not in rec.getMessage()
        assert "secret-query-tok" not in rec.getMessage()


def test_input_validation_rejects_invalid_args_before_http(monkeypatch):
    ctl = CgiControl()
    monkeypatch.setattr(
        ctl, "_do_http", lambda *_a, **_kw: pytest.fail("invalid input reached HTTP")
    )

    with pytest.raises(InputValidationError):
        ctl.set_wifi_power(1)  # type: ignore[arg-type]
    with pytest.raises(InputValidationError):
        ctl.connect_wifi("", "pw")
    with pytest.raises(InputValidationError):
        ctl.connect_wifi("ssid", 123)  # type: ignore[arg-type]
    with pytest.raises(InputValidationError):
        ctl.connect_wifi("ssid", "pw", bssid="   ")
    # Cyclic / deeply nested extra dict raises typed InputValidationError without leaking password.
    cyclic: dict = {}
    cyclic["self"] = cyclic
    with pytest.raises(InputValidationError) as e_cycle:
        ctl.connect_wifi("ssid", "super-secret", extra=cyclic)
    assert "super-secret" not in str(e_cycle.value)

    # Malformed non-int code in sensitive Wi-Fi response must not leak into error/logs.
    ctl_sens = CgiControl()
    monkeypatch.setattr(
        ctl_sens, "_do_http",
        _StubHttp([_ok_json({"code": "leaked-secret-code", "message": "leaked-msg"})]),
    )
    with pytest.raises(DeviceControlError) as e_sens:
        ctl_sens.connect_wifi("ssid", "super-secret")
    assert "leaked-secret-code" not in str(e_sens.value)
    assert "leaked-secret-code" not in str(e_sens.value.details)
    with pytest.raises(InputValidationError):
        ctl.check_internet(refresh=1)  # type: ignore[arg-type]
    with pytest.raises(InputValidationError):
        ctl.set_audio_enhance(1)  # type: ignore[arg-type]
    with pytest.raises(InputValidationError):
        ctl.trigger_capture(format="BMP")
    with pytest.raises(InputValidationError):
        ctl.trigger_capture(output="relative/path")
    with pytest.raises(InputValidationError):
        ctl.trigger_capture(output="/mnt/bad\x00dir")
    with pytest.raises(InputValidationError):
        ctl.trigger_capture(video_length_seconds=0)
    with pytest.raises(InputValidationError):
        ctl.trigger_capture(video_length_seconds=True)  # type: ignore[arg-type]


def test_redirect_and_malformed_redirect(monkeypatch):
    ctl = CgiControl(use_tls=True, port=443)
    stub = _StubHttp([
        (307, b"", "http://192.168.1.99:80/cgi-bin/entry.cgi/system/device-info"),
        _ok_json({"sFirmwareVersion": "1.3.4"}),
        (307, b"", "http://127.0.0.1:notaport/cgi-bin/entry.cgi/system/device-info"),
    ])
    monkeypatch.setattr(ctl, "_do_http", stub)

    res = ctl.get_device_info()
    assert res["sFirmwareVersion"] == "1.3.4"
    assert len(stub.calls) == 2
    assert ctl.use_tls is False and ctl.port == 80 and ctl.host == "127.0.0.1"

    with pytest.raises(TransportError) as bad_redir:
        ctl.get_device_info()
    assert bad_redir.value.code == "invalid_response"


def test_https_to_http_fallback_respects_post_replay_safety(monkeypatch):
    """M15/R2 M09-M10 regression: POST never replays on post-connect TLS/timeout errors; secondary hops stay non-retryable."""
    import ssl

    ctl = CgiControl(use_tls=True, port=443)
    # 1. GET falls back on TimeoutError (safe/idempotent).
    stub_get = _StubHttp([TimeoutError("read timed out"), _ok_json({"ok": True})])
    monkeypatch.setattr(ctl, "_do_http", stub_get)
    assert ctl.get_device_info()["ok"] is True
    assert len(stub_get.calls) == 2 and stub_get.calls[1]["port"] == 80

    # 2. POST does NOT replay on TimeoutError or post-connect ssl.SSLEOFError.
    for exc in (TimeoutError("read timed out"), ssl.SSLEOFError("EOF during read")):
        ctl_post = CgiControl(use_tls=True, port=443)
        stub_post = _StubHttp([exc])
        monkeypatch.setattr(ctl_post, "_do_http", stub_post)
        with pytest.raises(TransportError) as ambig:
            ctl_post.trigger_capture()
        assert ambig.value.code == "ambiguous_transport"
        assert ambig.value.retryable is False
        assert len(stub_post.calls) == 1

    # 3. POST DOES safely fall back on ConnectionRefusedError (guaranteed pre-send).
    ctl_post2 = CgiControl(use_tls=True, port=443)
    stub_post_refused = _StubHttp([
        ConnectionRefusedError("443 closed"),
        _ok_json({"code": 0, "dCapture": {"sID": "c1"}}),
    ])
    monkeypatch.setattr(ctl_post2, "_do_http", stub_post_refused)
    assert ctl_post2.trigger_capture()["dCapture"]["sID"] == "c1"
    assert len(stub_post_refused.calls) == 2 and stub_post_refused.calls[1]["port"] == 80

    # 4. Secondary hop (fallback or redirect) POST timeout MUST advertise retryable=False & ambiguous_transport.
    ctl_hop = CgiControl(use_tls=True, port=443)
    monkeypatch.setattr(ctl_hop, "_do_http", _StubHttp([
        ConnectionRefusedError("443 closed"),
        TimeoutError("http :80 read timeout"),
    ]))
    with pytest.raises(TransportError) as hop_err:
        ctl_hop.trigger_capture()
    assert hop_err.value.code == "ambiguous_transport"
    assert hop_err.value.retryable is False

    ctl_redir = CgiControl(use_tls=True, port=443)
    monkeypatch.setattr(ctl_redir, "_do_http", _StubHttp([
        (307, b"", "http://127.0.0.1:80/cgi-bin/entry.cgi/record/capture/start"),
        TimeoutError("redirect read timeout"),
    ]))
    with pytest.raises(TransportError) as redir_err:
        ctl_redir.trigger_capture()
    assert redir_err.value.code == "ambiguous_transport"
    assert redir_err.value.retryable is False

    # 5. R3-M05 regression: POST HTTP 502/504 are ambiguous -> retryable=False (while GET 503 stays retryable=True).
    for status in (502, 504):
        ctl_5xx = CgiControl()
        monkeypatch.setattr(ctl_5xx, "_do_http", _StubHttp([(status, b"bad gateway", None)]))
        with pytest.raises(TransportError) as post_5xx:
            ctl_5xx.trigger_capture()
        assert post_5xx.value.code == "http_error"
        assert post_5xx.value.retryable is False
