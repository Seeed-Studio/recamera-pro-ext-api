"""Stdlib Python helper for apps to call appmgr's scoped Device API Gateway.

Apps declaring ``permissions.device_api`` in ``manifest.json`` automatically
receive ``RECAMERA_APP_TOKEN`` and ``RECAMERA_DEVICE_GATEWAY_URL`` from
``appmgr`` at launch. Example::

    from kit.device_gateway import DeviceGatewayClient

    gw = DeviceGatewayClient.from_env()
    info = gw.get_device_info()
    jpeg_bytes = gw.capture_snapshot(stream="sub")
"""
from __future__ import annotations

import json
import os
import urllib.error
import urllib.request
from typing import Any, Optional


class DeviceGatewayClientError(RuntimeError):
    def __init__(self, status: int, code: str, message: str):
        super().__init__(message)
        self.status = int(status)
        self.code = code


class DeviceGatewayClient:
    """Thin authenticated client for ``/api/app-center/v1/device-gateway``."""

    def __init__(self, base_url: str, token: str, *, timeout: float = 10.0) -> None:
        if not base_url or not token:
            raise ValueError("base_url and token are required")
        self.base_url = base_url.rstrip("/")
        self.token = token
        self.timeout = float(timeout)

    @classmethod
    def from_env(cls, *, timeout: float = 10.0) -> "DeviceGatewayClient":
        base_url = os.environ.get(
            "RECAMERA_DEVICE_GATEWAY_URL",
            "http://127.0.0.1:8130/api/app-center/v1/device-gateway",
        )
        token = os.environ.get("RECAMERA_APP_TOKEN", "")
        if not token:
            raise DeviceGatewayClientError(
                401,
                "token_missing",
                "RECAMERA_APP_TOKEN is not set; declare permissions.device_api in manifest.json",
            )
        return cls(base_url, token, timeout=timeout)

    def _request(
        self,
        method: str,
        route: str,
        *,
        body: Optional[bytes] = None,
        content_type: Optional[str] = None,
    ) -> tuple[str, bytes]:
        url = f"{self.base_url}/{route.lstrip('/')}"
        headers = {"Authorization": f"Bearer {self.token}"}
        if content_type:
            headers["Content-Type"] = content_type
        req = urllib.request.Request(url, data=body, headers=headers, method=method.upper())
        opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
        try:
            with opener.open(req, timeout=self.timeout) as resp:
                return resp.headers.get("Content-Type", "application/octet-stream"), resp.read()
        except urllib.error.HTTPError as exc:
            raw = exc.read()
            code = "gateway_error"
            message = f"HTTP {exc.code}"
            try:
                parsed = json.loads(raw.decode("utf-8"))
                code = parsed.get("code", code)
                message = parsed.get("error", message)
            except Exception:
                pass
            raise DeviceGatewayClientError(exc.code, code, message) from exc
        except (OSError, urllib.error.URLError) as exc:
            raise DeviceGatewayClientError(502, "network_error", str(exc)) from exc

    def _json(self, method: str, route: str, payload: Any = None) -> Any:
        data = None
        ctype = None
        if payload is not None:
            data = json.dumps(payload, ensure_ascii=False).encode("utf-8")
            ctype = "application/json"
        _ctype, raw = self._request(method, route, body=data, content_type=ctype)
        return json.loads(raw.decode("utf-8")) if raw else {}

    def whoami(self) -> dict[str, Any]:
        return self._json("GET", "whoami")

    def get_device_info(self) -> dict[str, Any]:
        return self._json("GET", "device/info")

    def capture_snapshot(self, *, stream: str = "sub") -> bytes:
        route = "camera/snapshot?stream=main" if stream == "main" else "camera/snapshot"
        _ctype, raw = self._request("GET", route)
        return raw

    def get_storage_status(self) -> dict[str, Any]:
        return self._json("GET", "storage/status")

    def list_recordings(self) -> Any:
        return self._json("GET", "recordings")

    def get_gpio(self) -> Any:
        return self._json("GET", "gpio")

    def set_gpio(self, payload: dict[str, Any]) -> Any:
        return self._json("PUT", "gpio", payload)

    def play_audio(self, payload: dict[str, Any]) -> Any:
        return self._json("POST", "audio/play", payload)
