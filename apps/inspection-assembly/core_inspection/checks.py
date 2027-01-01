"""启动时必须拦下的配置错误。与 edge-inspection-surface 共用一份。

镜像里没有 jsonschema，所以会让断流保护失效的取值在代码里检查，不只写进 schema。
"""
from __future__ import annotations

import re
from typing import Any

STALE_FRAME_S_DEFAULT = 5.0
STALE_FRAME_S_MAX = 60.0


def stale_frame_s(modbus: dict[str, Any]) -> float:
    """取 `modbus.stale_frame_s`。NaN 或把毫秒当成秒，都等于关掉断流保护。"""
    value = modbus.get("stale_frame_s", STALE_FRAME_S_DEFAULT)
    if (isinstance(value, bool) or not isinstance(value, (int, float))
            or not 0 < value <= STALE_FRAME_S_MAX):
        raise ValueError("modbus.stale_frame_s must be a number of seconds, more than 0 "
                         f"and at most {STALE_FRAME_S_MAX:.0f}; got {value!r}")
    return float(value)


def reject_url_as_file(stream_id: str, uri: str, kind: str) -> None:
    """文件源没有断流保护，网络地址不能当文件打开。"""
    scheme = re.match(r"\s*([a-z][a-z0-9+.-]*)://", uri, re.I)
    if kind == "file" and scheme and scheme[1].lower() != "file":
        raise ValueError(f"source {stream_id}: a {scheme[1]}:// address cannot be used as "
                         "a file source. Use an rtsp:// address with kind rtsp")
