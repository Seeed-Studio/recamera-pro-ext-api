"""Thin ctypes wrapper around libvb_algo_c.so (zero Python tracker/analyzer logic)."""
from __future__ import annotations

import ctypes
import json
import os
from pathlib import Path
from typing import Any, Mapping, Sequence

VB_C_API_VERSION = 1
VB_C_OK = 0
VB_C_ERR = -1
VB_C_ERR_BUFFER_TOO_SMALL = -2


class VbAlgoError(RuntimeError):
    """Raised when libvb_algo_c.so reports an error or ABI mismatch."""


class VbCDet(ctypes.Structure):
    _fields_ = [
        ("track_id", ctypes.c_uint32), ("cx", ctypes.c_float), ("cy", ctypes.c_float),
        ("w", ctypes.c_float), ("h", ctypes.c_float), ("score", ctypes.c_float),
        ("class_id", ctypes.c_int32), ("vx", ctypes.c_float), ("vy", ctypes.c_float),
        ("hits", ctypes.c_uint32), ("misses", ctypes.c_uint32),
        ("last_seen_s", ctypes.c_double), ("kpts", ctypes.POINTER(ctypes.c_float)),
        ("kpt_count", ctypes.c_uint32),
    ]


class VbCFrameMeta(ctypes.Structure):
    _fields_ = [
        ("seq", ctypes.c_uint64), ("wall_ms", ctypes.c_double), ("t_mono_s", ctypes.c_double),
        ("src_w", ctypes.c_int32), ("src_h", ctypes.c_int32),
        ("model_w", ctypes.c_int32), ("model_h", ctypes.c_int32),
        ("align", ctypes.c_uint8), ("reserved", ctypes.c_uint8 * 7),
    ]


def resolve_library_path(explicit: str | os.PathLike[str] | None = None) -> Path:
    """Resolve libvb_algo_c.so from explicit arg, VB_ALGO_C_LIB env, or bundled lib/."""
    for candidate, desc in (
        (explicit, "explicit path"),
        (os.environ.get("VB_ALGO_C_LIB"), "VB_ALGO_C_LIB"),
        (Path(__file__).resolve().parent / "lib" / "libvb_algo_c.so", "bundled lib/"),
    ):
        if not candidate:
            continue
        path = Path(candidate)
        if path.is_file():
            return path
        if desc != "bundled lib/":
            raise VbAlgoError(f"libvb_algo_c.so missing at {desc}: {path}")
    raise VbAlgoError("bundled libvb_algo_c.so missing; set VB_ALGO_C_LIB")


def load_library(path: str | os.PathLike[str] | None = None) -> ctypes.CDLL:
    lib = ctypes.CDLL(str(resolve_library_path(path)))
    c_vp, c_cp, c_sz, c_i = ctypes.c_void_p, ctypes.c_char_p, ctypes.c_size_t, ctypes.c_int
    lib.vb_pipe_api_version.argtypes, lib.vb_pipe_api_version.restype = [], c_i
    lib.vb_pipe_create.argtypes, lib.vb_pipe_create.restype = [c_cp, c_cp, c_sz], c_vp
    lib.vb_pipe_destroy.argtypes, lib.vb_pipe_destroy.restype = [c_vp], None
    lib.vb_pipe_reconfigure.argtypes = [c_vp, c_cp, c_cp, c_cp, c_sz]
    lib.vb_pipe_reconfigure.restype = c_i
    lib.vb_pipe_step.argtypes = [
        c_vp, ctypes.POINTER(VbCFrameMeta), ctypes.POINTER(VbCDet), c_sz,
        c_cp, c_sz, ctypes.POINTER(c_sz), c_cp, c_sz,
    ]
    lib.vb_pipe_step.restype = c_i
    lib.vb_pipe_track_removed.argtypes = [
        c_vp, ctypes.c_uint32, ctypes.c_double, c_cp, c_sz, ctypes.POINTER(c_sz), c_cp, c_sz,
    ]
    lib.vb_pipe_track_removed.restype = c_i
    lib.vb_pipe_last_result.argtypes = [c_vp, c_cp, c_sz, ctypes.POINTER(c_sz)]
    lib.vb_pipe_last_result.restype = c_i
    if (ver := lib.vb_pipe_api_version()) != VB_C_API_VERSION:
        raise VbAlgoError(f"unsupported libvb_algo_c ABI version {ver}; expected {VB_C_API_VERSION}")
    return lib


def _check_int_range(val: Any, name: str, lo: int, hi: int) -> int:
    if isinstance(val, bool) or not isinstance(val, int) or not (lo <= val <= hi):
        raise VbAlgoError(f"{name} must be an integer in [{lo}, {hi}], got {val!r}")
    return val


def _check_uint(val: Any, name: str, limit: int) -> int:
    return _check_int_range(val, name, 0, limit)


def build_c_dets(items: Sequence[Mapping[str, Any]]) -> tuple[Any, int, list[Any]]:
    """Convert Python detection/track dicts into a ctypes array + keepalive kpt buffers."""
    if not items:
        return None, 0, []
    keepalive: list[Any] = []
    c_dets: list[VbCDet] = []
    for d in items:
        kpts_ptr, kpt_count = ctypes.POINTER(ctypes.c_float)(), 0
        if raw_kpts := d.get("kpts"):
            flat = [float(v) for kp in raw_kpts for v in kp]
            if len(flat) % 3 != 0:
                raise VbAlgoError("keypoints must be triples (x, y, conf)")
            buf = (ctypes.c_float * len(flat))(*flat)
            keepalive.append(buf)
            kpts_ptr, kpt_count = buf, len(flat) // 3
        c_dets.append(VbCDet(
            track_id=_check_uint(d.get("track_id", 0), "track_id", 0xFFFFFFFF),
            cx=float(d["cx"]), cy=float(d["cy"]), w=float(d["w"]), h=float(d["h"]),
            score=float(d["score"]),
            class_id=_check_int_range(d["class_id"], "class_id", -0x80000000, 0x7FFFFFFF),
            vx=float(d.get("vx", 0.0)), vy=float(d.get("vy", 0.0)),
            hits=_check_uint(d.get("hits", 1), "hits", 0xFFFFFFFF),
            misses=_check_uint(d.get("misses", 0), "misses", 0xFFFFFFFF),
            last_seen_s=float(d.get("last_seen_s", 0.0)), kpts=kpts_ptr, kpt_count=kpt_count,
        ))
    return (VbCDet * len(c_dets))(*c_dets), len(c_dets), keepalive


class VbPipeline:
    """Single-owner opaque handle wrapper over libvb_algo_c.so."""

    def __init__(
        self,
        config: Mapping[str, Any],
        *,
        lib: ctypes.CDLL | None = None,
        lib_path: str | os.PathLike[str] | None = None,
        initial_buf_size: int = 65536,
    ) -> None:
        self._lib = lib if lib is not None else load_library(lib_path)
        self._buf_size = max(1, int(initial_buf_size))
        self._out_buf = ctypes.create_string_buffer(self._buf_size)
        self._err_buf = ctypes.create_string_buffer(512)
        handle = self._lib.vb_pipe_create(
            json.dumps(config).encode("utf-8"), self._err_buf, len(self._err_buf)
        )
        if not handle:
            raise VbAlgoError(self._err_msg("vb_pipe_create failed"))
        self._handle: int | None = int(handle)

    def _err_msg(self, fallback: str) -> str:
        return self._err_buf.value.decode("utf-8", errors="replace").strip() or fallback

    def _ensure_open(self) -> int:
        if self._handle is None:
            raise VbAlgoError("VbPipeline handle is closed")
        return self._handle

    def _fetch_last(self, needed: int) -> dict[str, Any]:
        handle = self._ensure_open()
        cap = max(needed, self._buf_size * 2)
        self._out_buf, self._buf_size = ctypes.create_string_buffer(cap), cap
        out_len = ctypes.c_size_t(0)
        rc = self._lib.vb_pipe_last_result(handle, self._out_buf, cap, ctypes.byref(out_len))
        if rc != VB_C_OK:
            raise VbAlgoError(f"vb_pipe_last_result failed (rc={rc}, required={needed})")
        return json.loads(self._out_buf.raw[:out_len.value].decode("utf-8"))

    def _decode_rc(self, rc: int, out_len: ctypes.c_size_t, op: str) -> dict[str, Any]:
        if rc == VB_C_ERR_BUFFER_TOO_SMALL:
            # Step/removal already ran and is cached; read it without re-stepping.
            return self._fetch_last(int(out_len.value))
        if rc != VB_C_OK:
            raise VbAlgoError(self._err_msg(f"{op} failed (rc={rc})"))
        return json.loads(self._out_buf.raw[:out_len.value].decode("utf-8"))

    def step(
        self, *, seq: int, wall_ms: float, t_mono_s: float,
        src_w: int, src_h: int, model_w: int, model_h: int,
        align: int = 0, detections: Sequence[Mapping[str, Any]] = (),
    ) -> dict[str, Any]:
        handle = self._ensure_open()
        meta = VbCFrameMeta(
            seq=_check_uint(seq, "seq", 0xFFFFFFFFFFFFFFFF), wall_ms=float(wall_ms), t_mono_s=float(t_mono_s),
            src_w=_check_int_range(src_w, "src_w", 1, 0x7FFFFFFF),
            src_h=_check_int_range(src_h, "src_h", 1, 0x7FFFFFFF),
            model_w=_check_int_range(model_w, "model_w", 1, 0x7FFFFFFF),
            model_h=_check_int_range(model_h, "model_h", 1, 0x7FFFFFFF),
            align=_check_int_range(align, "align", 0, 1),
        )
        arr, count, _keepalive = build_c_dets(detections)
        out_len = ctypes.c_size_t(0)
        rc = self._lib.vb_pipe_step(
            handle, ctypes.byref(meta), arr, count, self._out_buf, self._buf_size,
            ctypes.byref(out_len), self._err_buf, len(self._err_buf),
        )
        return self._decode_rc(rc, out_len, "vb_pipe_step")

    def track_removed(self, track_id: int, t_mono_s: float) -> dict[str, Any]:
        handle = self._ensure_open()
        tid = _check_uint(track_id, "track_id", 0xFFFFFFFF)
        out_len = ctypes.c_size_t(0)
        rc = self._lib.vb_pipe_track_removed(
            handle, tid, float(t_mono_s), self._out_buf, self._buf_size,
            ctypes.byref(out_len), self._err_buf, len(self._err_buf),
        )
        return self._decode_rc(rc, out_len, "vb_pipe_track_removed")

    def reconfigure(self, analyzer_name: str, config: Mapping[str, Any]) -> None:
        rc = self._lib.vb_pipe_reconfigure(
            self._ensure_open(), analyzer_name.encode("utf-8"),
            json.dumps(config).encode("utf-8"), self._err_buf, len(self._err_buf),
        )
        if rc != VB_C_OK:
            raise VbAlgoError(self._err_msg(f"vb_pipe_reconfigure({analyzer_name}) failed"))

    def last_result(self) -> dict[str, Any]:
        out_len = ctypes.c_size_t(0)
        rc = self._lib.vb_pipe_last_result(
            self._ensure_open(), self._out_buf, self._buf_size, ctypes.byref(out_len)
        )
        if rc == VB_C_ERR_BUFFER_TOO_SMALL:
            return self._fetch_last(int(out_len.value))
        if rc != VB_C_OK:
            raise VbAlgoError("no cached result available")
        return json.loads(self._out_buf.raw[:out_len.value].decode("utf-8"))

    def close(self) -> None:
        if self._handle is not None:
            handle, self._handle = self._handle, None
            self._lib.vb_pipe_destroy(handle)

    def __enter__(self) -> "VbPipeline":
        return self

    def __exit__(self, *_exc: object) -> None:
        self.close()
