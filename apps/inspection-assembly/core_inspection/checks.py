"""启动时必须拦下的配置错误。与 edge-inspection-surface 共用一份。

镜像里没有 jsonschema，所以会让断流保护失效的取值在代码里检查，不只写进 schema。
"""
from __future__ import annotations

import re
from typing import Any

from .picture import MAX_ONE_LEVEL, MIN_CONTRAST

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


def picture_limits(source: dict[str, Any]) -> tuple[float, float]:
    """取一路的 `picture_check`：(min_contrast, max_one_level)。"""
    section = source.get("picture_check") or {}
    unknown = section.keys() - {"min_contrast", "max_one_level"}
    if unknown:
        raise ValueError(f"source {source.get('stream_id')}: picture_check has no setting "
                         f"{', '.join(sorted(unknown))}")
    limits = (section.get("min_contrast", MIN_CONTRAST),
              section.get("max_one_level", MAX_ONE_LEVEL))
    for name, value, top in zip(("min_contrast", "max_one_level"), limits, (255, 1)):
        if (isinstance(value, bool) or not isinstance(value, (int, float))
                or not 0 <= value <= top):
            raise ValueError(f"source {source.get('stream_id')}: picture_check.{name} must "
                             f"be a number from 0 to {top}; got {value!r}")
    return float(limits[0]), float(limits[1])


def picture_check_is_weak(limits: tuple[float, float]) -> bool:
    """放得比 3 和 0.99 更宽时，H.265 灰屏也会被当成正常画面。"""
    min_contrast, max_one_level = limits
    return min_contrast < 3 or max_one_level > 0.99
