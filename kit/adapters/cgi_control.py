"""
CgiControl -- workaround control plane over the device's existing entry.cgi.

L0 adapter layer (docs/guide/adapter-bootstrap.md §2.4 R4). This is the reverse-engineered
counterpart to `OfficialControl`: instead of a future versioned control API it
drives the endpoints the shipped firmware already exposes through nginx +
`entry.cgi`, so the 9 kit apps get a working `ControlPlane` on TODAY's firmware
with zero application changes (registry.py swaps `OfficialControl` in later).

Two capabilities, two very different mechanisms
-----------------------------------------------
* set_inference(enable/model/fps)  -- a real device endpoint exists:
      POST http://127.0.0.1/cgi-bin/entry.cgi/model/inference?id=<model_id>
      body JSON, all three fields optional and co-sendable:
          {"iEnable":0|1, "sModel":"<file>", "iFPS":<int >=0>}
      (handler model_api.cpp:1052). Success -> {"code":0,"message":"success"}.
      `iFPS` is the NPU inference throttle, NOT the video encoder frame rate.
  Auth: entry.cgi behind nginx trusts 127.0.0.1 (rest_api.cpp:auth_verify top
      level pass-through for HTTP_X_INTERNAL_FROM_LOCALHOST=1), so a plain
      localhost HTTP request needs no JWT. We speak HTTP over TCP to nginx, not
      the gmgr unix socket.

* snapshot()  -- entry.cgi has NO frame-grab endpoint (confirmed). So snapshot
      is implemented as a FRAME PROXY (adapter-bootstrap decision "方案 A"): pull a
      single frame through the kit's own FrameSource (whichever the registry
      selects -- official dma-buf broker or the ffmpeg RTSP workaround), then
      JPEG-encode it with OpenCV. No new frame-connection logic is invented here.

Stdlib only for HTTP (http.client) -- no third-party dependency. cv2 + numpy are
already present for the vision apps and are imported lazily inside snapshot() so
an audio-only venv can still import this module.
"""
from __future__ import annotations

import http.client
import json
import math
import re
import ssl
from typing import Any, Optional

from .official import ControlPlane
from kit.errors import (
    AdapterError,
    CapabilityError,
    ConfigurationError,
    DeviceControlError,
    InputValidationError,
    TransportError,
)
from kit.diagnostics import get_logger, redact_url


log = get_logger("control.cgi")

# entry.cgi is mounted under this nginx location; PATH_INFO is appended.
CGI_BASE = "/cgi-bin/entry.cgi"


def _parse_loopback_redirect(location: str, fallback_target: str):
    """Map a nginx redirect Location to (tls, port, path?query) on loopback.

    Only scheme/port/path are honoured; the host stays self.host (127.0.0.1)
    because entry.cgi skips JWT only for localhost callers.
    """
    from urllib.parse import urlsplit
    u = urlsplit(location)
    tls = (u.scheme or "https") == "https"
    port = u.port or (443 if tls else 80)
    target = (u.path or fallback_target) + (("?" + u.query) if u.query else "")
    return tls, port, target

INFERENCE_PATH = "/model/inference"
DEVICE_INFO_PATH = "/system/device-info"
RESOURCE_INFO_PATH = "/system/resource-info"
REBOOT_PATH = "/system/reboot"
LAN_INFO_PATH = "/network/lan"
WLAN_INFO_PATH = "/network/wlan"
WIFI_STATUS_PATH = "/network/wifi-status"
WIFI_LIST_PATH = "/network/wifi-list"
WIFI_CONNECT_PATH = "/network/wifi"
WIFI_INTERNET_PATH = "/network/wifi-internet"
AUDIO_ENHANCE_PATH = "/audio/enhance"
CAPTURE_START_PATH = "/record/capture/start"
CAPTURE_STATUS_PATH = "/record/capture/status"

_CAPTURE_FORMATS = frozenset({"JPG", "RAW", "MP4"})
_SECRET_TEXT_RE = re.compile(
    r'("(?:s?password|token|secret|api_?key|jwt)"\s*:\s*")([^"]*)(")',
    re.IGNORECASE,
)


def _redact_path(path: str) -> str:
    """Redact secret query parameters in an entry.cgi path for logs/errors."""
    if "?" not in path:
        return path
    redacted = redact_url("http://localhost" + path)
    prefix = "http://localhost"
    return redacted[len(prefix):] if redacted.startswith(prefix) else path


def _safe_excerpt(raw: bytes, *, sensitive: bool) -> str:
    if sensitive:
        return "<redacted>"
    text = raw[:200].decode("utf-8", "replace")
    return _SECRET_TEXT_RE.sub(r"\1***\3", text)


class _PreSendConnectError(OSError):
    """Wraps a TCP/TLS connect failure guaranteed to occur before request bytes are sent."""


def _is_safe_http_fallback_error(method: str, exc: BaseException) -> bool:
    """Return True only when falling back from HTTPS to HTTP :80 cannot replay a mutation.

    For non-idempotent methods, only connection-establishment failures
    (``_PreSendConnectError`` / ``ConnectionRefusedError``) guarantee that zero
    request bytes were transmitted; post-connect TLS/timeout errors are ambiguous.
    """
    if method.upper() in ("GET", "HEAD"):
        return True
    return isinstance(exc, (_PreSendConnectError, ConnectionRefusedError))


def _make_transport_error(
    method: str,
    safe_path: str,
    exc: BaseException,
    *,
    operation: str,
    message: str,
    details: dict[str, Any],
) -> TransportError:
    """Classify a transport error uniformly across initial, fallback, and redirect hops."""
    is_read = method.upper() in ("GET", "HEAD")
    pre_send = isinstance(exc, (_PreSendConnectError, ConnectionRefusedError))
    ambiguous = (not is_read) and (not pre_send)
    return TransportError(
        message,
        operation=operation,
        code="ambiguous_transport" if ambiguous else "transport_error",
        retryable=not ambiguous,
        details=details,
    )


class CgiControl(ControlPlane):
    """Control plane backed by the device's existing `entry.cgi` endpoints.

    Signature mirrors the other adapters (accepts and ignores extra kw) so the
    registry can construct it with the same `**kw` it passes everywhere.
    """

    def __init__(self, host: str = "127.0.0.1", port: int = 443,
                 use_tls: bool = True, model_id: int = 0, timeout: float = 10.0,
                 frame_url: Optional[str] = None, verbose: bool = True,
                 **_ignored):
        self.host = str(host).strip()
        if not self.host:
            raise ConfigurationError(
                "entry.cgi host must not be empty",
                operation="control.open",
            )
        try:
            self.port = int(port)
            self.model_id = int(model_id)
            self.timeout = float(timeout)
        except (TypeError, ValueError) as exc:
            raise ConfigurationError(
                "entry.cgi port, model_id, and timeout must be numeric",
                operation="control.open",
                details={"port": repr(port), "model_id": repr(model_id),
                         "timeout": repr(timeout)},
            ) from exc
        if not 1 <= self.port <= 65535:
            raise ConfigurationError(
                "entry.cgi port must be between 1 and 65535",
                operation="control.open",
                details={"port": self.port},
            )
        if self.model_id < 0:
            raise ConfigurationError(
                "entry.cgi model_id must be non-negative",
                operation="control.open",
                details={"model_id": self.model_id},
            )
        if not math.isfinite(self.timeout) or self.timeout <= 0:
            raise ConfigurationError(
                "entry.cgi timeout must be finite and positive",
                operation="control.open",
                details={"timeout": self.timeout},
            )
        # nginx redirects plain HTTP (port 80) to HTTPS with a 307, so entry.cgi
        # is reachable only over TLS (self-signed cert). Default to HTTPS on 443.
        self.use_tls = bool(use_tls)
        # Optional RTSP url override forwarded to the workaround FrameSource;
        # None lets the registry/FrameSource use its own default sub-stream.
        self.frame_url = frame_url
        self.verbose = verbose

    # -- low-level HTTP to entry.cgi (localhost, no JWT) -------------------- #
    def _do_http(self, tls: bool, port: int, method: str, target: str,
                 body: Optional[bytes], headers: dict):
        """One raw request; returns (status, body_bytes, Location-or-None)."""
        if tls:
            # Cert is self-signed and this is a loopback request; skip verify.
            ctx = ssl._create_unverified_context()
            conn = http.client.HTTPSConnection(self.host, port,
                                               timeout=self.timeout,
                                               context=ctx)
        else:
            conn = http.client.HTTPConnection(self.host, port,
                                              timeout=self.timeout)
        try:
            connect = getattr(conn, "connect", None)
            if callable(connect):
                try:
                    connect()
                except (OSError, ssl.SSLError) as exc:
                    raise _PreSendConnectError(str(exc)) from exc
            conn.request(method, target, body=body, headers=headers)
            resp = conn.getresponse()
            get_header = getattr(resp, "getheader", None)
            location = get_header("Location") if callable(get_header) else None
            return resp.status, resp.read(), location
        finally:
            conn.close()

    def _follow_redirect(self, method: str, safe_path: str, location: str,
                         target: str, body: Optional[bytes], headers: dict):
        try:
            tls, port, new_target = _parse_loopback_redirect(location, target)
        except ValueError as err:
            log.error("entry.cgi invalid redirect method=%s path=%s", method, safe_path)
            raise TransportError(
                f"entry.cgi {method} {safe_path} returned malformed redirect",
                operation="control.http.redirect",
                code="invalid_response",
                details={"method": method, "path": safe_path},
            ) from err
        try:
            status, raw, _ = self._do_http(tls, port, method, new_target, body, headers)
            return tls, port, status, raw
        except (OSError, ssl.SSLError, http.client.HTTPException) as err:
            log.error("entry.cgi redirect failed method=%s path=%s: %s",
                      method, safe_path, err)
            raise _make_transport_error(
                method, safe_path, err,
                operation="control.http.redirect",
                message=f"entry.cgi {method} {safe_path} redirect failed: {err}",
                details={"method": method, "path": safe_path, "port": port, "tls": tls},
            ) from err

    def _request(self, method: str, path: str,
                 body: Optional[bytes] = None,
                 *, sensitive: bool = False,
                 allow_list: bool = False) -> dict:
        """Send one HTTP request to entry.cgi and return the parsed JSON dict."""
        safe_path = _redact_path(path)
        headers = {"Host": "localhost", "Connection": "close"}
        if body is not None:
            headers["Content-Type"] = "application/json"
        target = CGI_BASE + path
        tls, port = self.use_tls, self.port
        try:
            status, raw, location = self._do_http(tls, port, method, target,
                                                  body, headers)
        except (OSError, ssl.SSLError, http.client.HTTPException) as first_error:
            if not tls or not _is_safe_http_fallback_error(method, first_error):
                raise _make_transport_error(
                    method, safe_path, first_error,
                    operation="control.http",
                    message=f"entry.cgi {method} {safe_path} transport failed: {first_error}",
                    details={"method": method, "path": safe_path,
                             "host": self.host, "port": port},
                ) from first_error
            try:
                status, raw, location = self._do_http(False, 80, method, target,
                                                      body, headers)
            except (OSError, ssl.SSLError,
                    http.client.HTTPException) as fallback_error:
                log.error("entry.cgi transport failed method=%s path=%s: %s",
                          method, safe_path, fallback_error)
                raise _make_transport_error(
                    method, safe_path, fallback_error,
                    operation="control.http",
                    message=f"entry.cgi {method} {safe_path} was unreachable over HTTPS and HTTP",
                    details={"method": method, "path": safe_path,
                             "host": self.host, "https_port": port,
                             "http_port": 80},
                ) from fallback_error
            tls, port = False, 80
        if status in (301, 302, 307, 308) and location:
            tls, port, status, raw = self._follow_redirect(
                method, safe_path, location, target, body, headers
            )
        if 200 <= status < 300:
            self.use_tls, self.port = tls, port

        if not (200 <= status < 300):
            excerpt = _safe_excerpt(raw, sensitive=sensitive)
            log.error("entry.cgi rejected method=%s path=%s status=%d response=%s",
                      method, safe_path, status, excerpt)
            is_read = method.upper() in ("GET", "HEAD")
            raise TransportError(
                "entry.cgi %s %s -> HTTP %d: %s"
                % (method, safe_path, status, excerpt),
                operation="control.http",
                code="http_error",
                retryable=is_read and status >= 500,
                details={"method": method, "path": safe_path, "status": status},
            )
        return self._decode_response(
            method, safe_path, raw, sensitive=sensitive, allow_list=allow_list
        )

    def _decode_response(self, method: str, safe_path: str, raw: bytes,
                         *, sensitive: bool, allow_list: bool = False) -> dict:
        try:
            data = json.loads(raw.decode("utf-8"))
        except Exception as e:
            excerpt = _safe_excerpt(raw, sensitive=sensitive)
            log.error("entry.cgi invalid JSON method=%s path=%s response=%s",
                      method, safe_path, excerpt)
            raise TransportError(
                "entry.cgi %s %s -> non-JSON response (%s): %s"
                % (method, safe_path, e, excerpt),
                operation="control.decode",
                code="invalid_response",
                details={"method": method, "path": safe_path},
            ) from e

        allowed_types = (dict, list) if allow_list else (dict,)
        if not isinstance(data, allowed_types):
            log.error("entry.cgi unexpected JSON type method=%s path=%s type=%s",
                      method, safe_path, type(data).__name__)
            raise TransportError(
                "entry.cgi %s %s -> unexpected JSON type %s"
                % (method, safe_path, type(data).__name__),
                operation="control.decode",
                code="invalid_response",
                details={"method": method, "path": safe_path,
                         "json_type": type(data).__name__},
            )

        # entry.cgi envelope: {"code":0,"message":"success", ...payload...}.
        if isinstance(data, dict) and "code" in data:
            code = data["code"]
            if type(code) is not int or code != 0:
                safe_code = code if type(code) is int else ("<redacted>" if sensitive else code)
                msg = "<redacted>" if sensitive else data.get("message")
                log.error("entry.cgi API error method=%s path=%s code=%s message=%s",
                          method, safe_path, safe_code, msg)
                raise DeviceControlError(
                    "entry.cgi %s %s -> code=%s message=%s"
                    % (method, safe_path, safe_code, msg),
                    operation="control.request",
                    details={"method": method, "path": safe_path,
                             "native_code": safe_code,
                             "message": msg},
                )
        log.debug("entry.cgi request succeeded method=%s path=%s", method, safe_path)
        return data if isinstance(data, dict) else {"data": data}

    def _inference_query(self) -> str:
        return "%s?id=%d" % (INFERENCE_PATH, self.model_id)

    # -- ControlPlane ABC --------------------------------------------------- #
    def set_inference(self, *, enable: bool, model: Optional[str] = None,
                      fps: Optional[int] = None) -> dict:
        """Enable/disable inference and optionally switch model / set NPU fps.

        Maps to POST /model/inference?id=<model_id> with a JSON body carrying
        only the fields actually supplied (the handler treats each key as an
        independent optional update).
        """
        if not isinstance(enable, bool):
            raise InputValidationError(
                "enable must be bool",
                operation="control.set_inference",
                details={"enable": repr(enable)},
            )
        payload: dict = {"iEnable": 1 if enable else 0}
        if model is not None:
            if not isinstance(model, str) or not model.strip():
                raise InputValidationError(
                    "model must be a non-empty path string",
                    operation="control.set_inference",
                    details={"model": repr(model)},
                )
            payload["sModel"] = model
        if fps is not None:
            if isinstance(fps, bool):
                raise InputValidationError(
                    "fps must be a non-negative integer",
                    operation="control.set_inference",
                    details={"fps": repr(fps)},
                )
            try:
                parsed_fps = int(fps)
            except (TypeError, ValueError) as exc:
                raise InputValidationError(
                    "fps must be a non-negative integer",
                    operation="control.set_inference",
                    details={"fps": repr(fps)},
                ) from exc
            if parsed_fps < 0 or parsed_fps != fps:
                raise InputValidationError(
                    "fps must be a non-negative integer",
                    operation="control.set_inference",
                    details={"fps": repr(fps)},
                )
            payload["iFPS"] = parsed_fps
        body = json.dumps(payload).encode("utf-8")
        return self._request("POST", self._inference_query(), body=body)

    def get_inference(self) -> dict:
        """Read current inference state (helper for verification / callers).

        Returns the handler payload, e.g.
        {"iEnable","sModel","iFPS","iActualFPS","sStatus", ...}.
        """
        return self._request("GET", self._inference_query())

    # -- System info & operations ------------------------------------------- #
    def get_device_info(self) -> dict[str, Any]:
        """Read device hardware/firmware identity (GET /system/device-info)."""
        return self._request("GET", DEVICE_INFO_PATH)

    def get_resource_info(self) -> dict[str, Any]:
        """Read CPU, NPU, memory, and storage utilization (GET /system/resource-info)."""
        return self._request("GET", RESOURCE_INFO_PATH)

    def reboot(self) -> dict[str, Any]:
        """Request a device reboot (POST /system/reboot)."""
        return self._request("POST", REBOOT_PATH)

    # -- Network & Wi-Fi ---------------------------------------------------- #
    def get_lan_info(self) -> dict[str, Any]:
        """Read wired Ethernet configuration/status (GET /network/lan)."""
        return self._request("GET", LAN_INFO_PATH)

    def get_wlan_info(self) -> dict[str, Any]:
        """Read wireless interface configuration/status (GET /network/wlan)."""
        return self._request("GET", WLAN_INFO_PATH)

    def get_wifi_status(self) -> dict[str, Any]:
        """Read Wi-Fi radio and association status (GET /network/wifi-status)."""
        return self._request("GET", WIFI_STATUS_PATH)

    def set_wifi_power(self, enabled: bool) -> dict[str, Any]:
        """Toggle Wi-Fi radio power (POST /network/wifi-status?power=on|off)."""
        if not isinstance(enabled, bool):
            raise InputValidationError(
                "enabled must be bool",
                operation="control.set_wifi_power",
                details={"enabled": repr(enabled)},
            )
        state = "on" if enabled else "off"
        return self._request("POST", f"{WIFI_STATUS_PATH}?power={state}")

    def scan_wifi(self) -> list[dict[str, Any]]:
        """Scan visible Wi-Fi networks (GET /network/wifi-list)."""
        resp = self._request("GET", WIFI_LIST_PATH, allow_list=True)
        items: Any = None
        for key in ("data", "list", "wifiList"):
            candidate = resp.get(key)
            if isinstance(candidate, list):
                items = candidate
                break
        if items is None or not all(isinstance(entry, dict) for entry in items):
            raise TransportError(
                "entry.cgi GET /network/wifi-list -> expected a JSON list of Wi-Fi entries",
                operation="control.scan_wifi",
                code="invalid_response",
                details={"path": WIFI_LIST_PATH},
            )
        return items

    def connect_wifi(
        self,
        ssid: str,
        password: str = "",
        *,
        bssid: Optional[str] = None,
        extra: Optional[dict[str, Any]] = None,
    ) -> dict[str, Any]:
        """Connect the device to a Wi-Fi network (POST /network/wifi).

        Credentials are never logged or embedded in error messages.
        """
        if not isinstance(ssid, str) or not ssid.strip():
            raise InputValidationError(
                "ssid must be a non-empty string",
                operation="control.connect_wifi",
            )
        if not isinstance(password, str):
            raise InputValidationError(
                "password must be a string",
                operation="control.connect_wifi",
            )
        payload: dict[str, Any] = {"sSsid": ssid, "sPassword": password}
        if bssid is not None:
            if not isinstance(bssid, str) or not bssid.strip():
                raise InputValidationError(
                    "bssid must be a non-empty string when provided",
                    operation="control.connect_wifi",
                )
            payload["sBssid"] = bssid
        if extra is not None:
            if not isinstance(extra, dict):
                raise InputValidationError(
                    "extra must be a dict when provided",
                    operation="control.connect_wifi",
                )
            for key, value in extra.items():
                if not isinstance(key, str):
                    raise InputValidationError(
                        "extra keys must be strings",
                        operation="control.connect_wifi",
                    )
                if key not in ("sSsid", "sPassword", "sBssid"):
                    payload[key] = value
        try:
            body = json.dumps(payload, allow_nan=False, separators=(",", ":")).encode("utf-8")
        except (TypeError, ValueError, RecursionError) as exc:
            raise InputValidationError(
                "connect_wifi payload is not JSON-serializable",
                operation="control.connect_wifi",
            ) from exc
        return self._request("POST", WIFI_CONNECT_PATH, body=body, sensitive=True)

    def check_internet(self, refresh: bool = False) -> dict[str, Any]:
        """Check Internet reachability (GET /network/wifi-internet?refresh=0|1)."""
        if not isinstance(refresh, bool):
            raise InputValidationError(
                "refresh must be bool",
                operation="control.check_internet",
                details={"refresh": repr(refresh)},
            )
        flag = 1 if refresh else 0
        return self._request("GET", f"{WIFI_INTERNET_PATH}?refresh={flag}")

    # -- Audio enhancement -------------------------------------------------- #
    def get_audio_enhance(self) -> dict[str, Any]:
        """Read firmware audio enhancement (VQE/AEC) state (GET /audio/enhance).

        V1.3.x firmware returns ``{"bEnable": 0|1, "sCardName": "ai_main"}``.
        Prefers ``bEnable``; when a legacy payload only supplies ``iEnable``,
        populates ``bEnable`` from ``iEnable`` while preserving original fields.
        """
        data = self._request("GET", AUDIO_ENHANCE_PATH)
        if "bEnable" not in data and "iEnable" in data:
            legacy = data["iEnable"]
            if isinstance(legacy, bool) or (type(legacy) is int and legacy in (0, 1)):
                data = dict(data)
                data["bEnable"] = 1 if legacy else 0
        return data

    def set_audio_enhance(self, enabled: bool) -> dict[str, Any]:
        """Enable or disable firmware audio enhancement (POST /audio/enhance)."""
        if not isinstance(enabled, bool):
            raise InputValidationError(
                "enabled must be bool",
                operation="control.set_audio_enhance",
                details={"enabled": repr(enabled)},
            )
        body = json.dumps({"bEnable": 1 if enabled else 0}, separators=(",", ":")).encode("utf-8")
        return self._request("POST", AUDIO_ENHANCE_PATH, body=body)

    # -- Storage & capture -------------------------------------------------- #
    def trigger_capture(
        self,
        *,
        output: Optional[str] = None,
        format: str = "JPG",
        video_length_seconds: Optional[int] = None,
    ) -> dict[str, Any]:
        """Trigger a firmware-managed capture (POST /record/capture/start)."""
        if not isinstance(format, str) or not format.strip():
            raise InputValidationError(
                "format must be a non-empty string",
                operation="control.trigger_capture",
                details={"format": repr(format)},
            )
        fmt = format.strip().upper()
        if fmt not in _CAPTURE_FORMATS:
            raise InputValidationError(
                f"format must be one of {sorted(_CAPTURE_FORMATS)}, got {format!r}",
                operation="control.trigger_capture",
                details={"format": format, "allowed": sorted(_CAPTURE_FORMATS)},
            )
        payload: dict[str, Any] = {"sFormat": fmt}
        if output is not None:
            if (not isinstance(output, str) or not output.strip()
                    or "\x00" in output or not output.startswith("/")):
                raise InputValidationError(
                    "output must be a non-empty absolute on-device path",
                    operation="control.trigger_capture",
                    details={"output": repr(output)},
                )
            payload["sOutput"] = output
        if video_length_seconds is not None:
            if (isinstance(video_length_seconds, bool)
                    or not isinstance(video_length_seconds, int)
                    or video_length_seconds <= 0):
                raise InputValidationError(
                    "video_length_seconds must be a positive integer",
                    operation="control.trigger_capture",
                    details={"video_length_seconds": repr(video_length_seconds)},
                )
            payload["iVideoLengthSeconds"] = video_length_seconds
        body = json.dumps(payload, separators=(",", ":")).encode("utf-8")
        return self._request("POST", CAPTURE_START_PATH, body=body)

    def get_capture_status(self) -> dict[str, Any]:
        """Read firmware capture pipeline status (GET /record/capture/status)."""
        return self._request("GET", CAPTURE_STATUS_PATH)

    def snapshot(self) -> bytes:
        """Grab one frame via the kit FrameSource and return JPEG bytes.

        entry.cgi has no frame-grab endpoint, so this proxies a single frame
        through whichever FrameSource the capability registry selects (official
        broker or ffmpeg RTSP workaround), then JPEG-encodes it with OpenCV.
        """
        try:
            import cv2
        except Exception as e:  # pragma: no cover - device has cv2
            raise CapabilityError(
                f"snapshot requires OpenCV (cv2): {e}",
                operation="control.snapshot",
                code="opencv_unavailable",
            ) from e
        try:
            from .registry import select_frame_source
        except Exception as e:
            raise CapabilityError(
                f"snapshot frame-source registry is unavailable: {e}",
                operation="control.snapshot",
                code="frame_source_unavailable",
            ) from e

        url = self.frame_url or _DEFAULT_URL()
        # prefer_rga=False: a one-shot snapshot has no throughput need, and the
        # RGA hardware NV12->RGB path in OfficialFrameSource can fault on some
        # librga builds; the OpenCV convert is correct and safe. The kwarg is
        # ignored by the ffmpeg/snapshot workaround sources (they take **_ignored).
        try:
            src = select_frame_source(url=url, prefer_rga=False)
        except (OSError, ConnectionError, TimeoutError) as exc:
            log.error("snapshot frame source unavailable url=%s: %s",
                      redact_url(url), exc)
            raise TransportError(
                f"snapshot frame source is unavailable: {exc}",
                operation="control.snapshot.open",
                retryable=True,
                details={"url": redact_url(url)},
            ) from exc
        except Exception as exc:
            log.error("snapshot frame source setup failed url=%s: %s",
                      redact_url(url), exc)
            raise AdapterError(
                f"snapshot frame source setup failed: {exc}",
                operation="control.snapshot.open",
                details={"url": redact_url(url)},
            ) from exc

        iterator = None
        frame = None
        try:
            iterator = iter(src.frames())
            try:
                frame = next(iterator)
            except StopIteration as exc:
                raise TransportError(
                    "snapshot frame source ended before producing a frame",
                    operation="control.snapshot.acquire",
                    retryable=True,
                    details={"url": redact_url(url)},
                ) from exc

            # Encode while the source and any borrowed frame lease are still
            # alive.  Closing the source first was harmless for owned ffmpeg
            # frames but invalid for a future zero-copy/broker-backed frame.
            arr = frame.data
            fmt = str(frame.fmt).upper()
            if fmt == "RGB":
                bgr = arr[:, :, ::-1]
            elif fmt == "BGR":
                bgr = arr
            elif fmt in ("GRAY", "GREY", "Y8"):
                bgr = arr
            else:
                raise AdapterError(
                    f"snapshot does not support frame format {frame.fmt!r}",
                    operation="control.snapshot.encode",
                    code="unsupported_format",
                    details={"format": frame.fmt},
                )
            try:
                ok, buf = cv2.imencode(".jpg", bgr)
            except Exception as exc:
                raise AdapterError(
                    f"JPEG encoding failed: {exc}",
                    operation="control.snapshot.encode",
                ) from exc
            if not ok:
                raise AdapterError(
                    "JPEG encoder rejected the frame",
                    operation="control.snapshot.encode",
                    code="encode_failed",
                )
            return bytes(buf.tobytes())
        finally:
            if frame is not None:
                release = getattr(frame, "release", None)
                if callable(release):
                    try:
                        release()
                    except Exception as exc:
                        log.warning("snapshot frame release failed: %s", exc)
            close_iterator = getattr(iterator, "close", None)
            if callable(close_iterator):
                try:
                    close_iterator()
                except Exception as exc:
                    log.warning("snapshot iterator close failed: %s", exc)
            try:
                src.close()
            except Exception as exc:
                log.warning("snapshot frame source close failed: %s", exc)


def _DEFAULT_URL() -> str:
    """Default RTSP sub-stream for the workaround FrameSource (imported lazily
    so this module stays importable without numpy/cv2)."""
    from .frame_source import DEFAULT_SUB_STREAM
    return DEFAULT_SUB_STREAM
