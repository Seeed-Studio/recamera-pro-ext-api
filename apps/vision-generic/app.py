#!/usr/bin/env python3
"""Config-driven generic vision App Center application for reCamera Pro (RV1126B)."""
from __future__ import annotations

import collections, logging, os, sys, threading, time
from typing import Any

from kit.app import App, run_app

from config_bridge import (
    PROFILE_DEFAULT_MODEL,
    ConfigError,
    build_vb_config,
    resolve_catalog_model_classes,
    resolve_safe_model_path,
    verify_model_sha256,
    verify_profile_model_compatibility,
)
from config_checks import has_vb_config_override, opt_str, parse_json_field
from decoder import LetterboxGeom, decode_outputs, label_for
from preview_server import FrameStore, cap_osd_payload, start_preview_server
from profiles import build_profile
from profiles.base import FrameContext, now_ms
from profiles.parking import preflight_parking_state
from vb_algo_ctypes import VbAlgoError, VbPipeline

APP_ID, APP_VERSION, OSD_MAX_HZ, OSD_MAX_BYTES = "vision-generic", "0.1.1", 60.0, 64 * 1024
LOG = logging.getLogger(APP_ID)
_FLAT_KEYS = (
    "profile", "model_path", "confidence", "iou", "tracker_enabled", "track_iou", "track_max_lost",
    "window_size", "min_hits", "cooldown_s", "publish_hz", "classes_filter",
    "labels_json", "analyzers_json", "vb_config_json", "device_id", "stream_id",
    "topic_root", "mqtt_host", "mqtt_port", "mqtt_username", "mqtt_password",
    "status_interval", "preview_port", "preview_bind", "preview_token",
    "preview_advertise_host", "model_sha256", "max_fps",
    "site_id", "capacity", "initial_occupancy", "entry_direction", "unknown_after_s", "state_dir",
)
_RESTART_RAW_KEYS = (
    "model_path", "model_sha256", "analyzers_json", "vb_config_json", "window_size", "min_hits", "cooldown_s",
    "site_id", "capacity", "initial_occupancy", "entry_direction", "unknown_after_s", "state_dir",
)


def _model_id(path: str, sha_hex: str) -> str:
    stem = os.path.splitext(os.path.basename(path))[0] if path else "unknown"
    return f"{stem}@{sha_hex[:12]}" if sha_hex else stem


class VisionGenericApp(App):
    """Thin kit.app.App shell delegating tracking & rules to libvb_algo_c.so."""

    id, name, owns_loop, model_frame, input_size = APP_ID, "Generic Vision Base", True, "hw-direct", 640
    profile, confidence, iou, tracker_enabled = "esk_hub_v1", 0.35, 0.45, True
    track_iou, track_max_lost, window_size, min_hits = 0.2, 0.75, 8, 5
    cooldown_s, publish_hz, max_fps = 5.0, 1.0, 0.0
    model_path = state_dir = classes_filter = labels_json = analyzers_json = vb_config_json = ""
    device_id, stream_id, topic_root, site_id, entry_direction = "recamera-pro-01", "cam-0", "", "default-site", "forward"
    mqtt_host = mqtt_username = mqtt_password = preview_advertise_host = model_sha256 = ""
    preview_bind, preview_token = "127.0.0.1", ""
    mqtt_port, status_interval, preview_port, capacity, initial_occupancy = 1883, 30, 0, 50, 0
    unknown_after_s = 10.0

    def __init__(self) -> None:
        super().__init__()
        self._vb_config: dict[str, Any] = {}
        self._pipeline: VbPipeline | None = None
        self._profile = self._preview_server = None
        self._frame_store = FrameStore()
        self._frame_times: collections.deque[float] = collections.deque(maxlen=60)
        self._last_osd_ts, self._stream_state, self._stop, self._model_digest = -1e9, "reconnecting", False, ""
        self._restart_raw: dict[str, Any] = {}
        self._selected_model_classes: list[str] = []
        self._selected_model_logical: str = ""
        self._resolved_model_path: str = ""
        self._model_handle: Any = None
        self._cli_model_path: str = ""
        self._app_dir: str | None = None
        self._cfg_lock = threading.Lock()
        self._conf_override: float | None = None
        self._persisted_conf: float = float(self.confidence)
        self._last_frame_mono: float | None = None
        self._hb_stop = threading.Event()
        self._hb_thread: threading.Thread | None = None

    def start(self, model_path: str | None = None, **kwargs: Any):
        """Route explicit Kit --model overrides through setup() validation before NPU load."""
        self._cli_model_path = model_path or ""
        try:
            return super().start(None, **kwargs)
        finally:
            self._cli_model_path = ""

    def _bind_class_names(self, decls: list[dict], app_dir: str | None) -> None:
        self._app_dir = app_dir
        super()._bind_class_names(decls, app_dir)

    def _flat_config(self, src: dict[str, Any] | None = None) -> dict[str, Any]:
        if src is not None and not isinstance(src, dict):
            raise ConfigError("reload config must be a mapping")
        base = {k: getattr(self, k) for k in _FLAT_KEYS}
        base.update(self._restart_raw)
        base["confidence"] = self._persisted_conf
        if src is not None:
            base.update({k: v for k, v in src.items() if v is not None})
        return base

    def _declared_model_classes(self) -> list[str]:
        if self._selected_model_classes:
            return list(self._selected_model_classes)
        models = (self._manifest or {}).get("models") or []
        if not models or "classes" not in models[0] or models[0]["classes"] is None:
            return []
        from kit import config as _cfg
        from kit.app import resolve_class_names
        app_dir = (self._rt.get("app_dir") if self._rt else None) or self._app_dir or _cfg.app_dir_of(self)
        resolved = resolve_class_names(models[0]["classes"], app_dir=app_dir, who=APP_ID)
        if resolved is None:
            raise ConfigError(f"could not resolve manifest models[0].classes={models[0]['classes']!r}")
        return list(resolved)

    def _sync_from_vb_config(self, cfg: dict[str, Any]) -> None:
        out_opts, s0, mqtt = cfg["app"]["options"]["output"], cfg["streams"][0], cfg["mqtt"]
        for k, v in (
            ("profile", out_opts["profile"]), ("device_id", cfg["device_id"]), ("stream_id", s0["stream_id"]),
            ("confidence", float(cfg["backend"]["score_threshold"])), ("iou", float(cfg["backend"]["nms_threshold"])),
            ("tracker_enabled", bool(cfg["tracker"].get("enabled", True))), ("preview_port", int(out_opts["preview_port"])),
            ("preview_bind", str(out_opts["preview_bind"])), ("preview_token", str(out_opts["preview_token"])),
            ("publish_hz", float(out_opts["publish_hz"])), ("max_fps", float(s0["options"]["max_fps"])),
            ("topic_root", mqtt["topic_root"]), ("mqtt_host", mqtt["host"]), ("mqtt_port", int(mqtt["port"])),
            ("status_interval", int(round(mqtt["status_interval_s"]))),
            ("site_id", str(out_opts.get("site_id", "default-site"))),
            ("capacity", int(out_opts.get("capacity", 50))),
            ("initial_occupancy", int(out_opts.get("initial_occupancy", 0))),
            ("entry_direction", str(out_opts.get("entry_direction", "forward"))),
            ("unknown_after_s", float(out_opts.get("unknown_after_s", 10.0))),
            ("state_dir", str(out_opts.get("state_dir", ""))),
        ):
            setattr(self, k, v)

    def _prepare_model_selection(
        self,
        init_flat: dict[str, Any],
        vb_config: dict[str, Any],
        app_dir: str,
        *,
        preloaded_path: str = "",
    ) -> tuple[str, str, list[str], str]:
        """Unified validation for catalog, custom, CLI --model, and preloaded models before NPU/pipeline load."""
        profile = vb_config["app"]["options"]["output"]["profile"]
        has_vb_ov = has_vb_config_override(init_flat)
        flat_mp = opt_str(init_flat, "model_path", "")
        cfg_mp = str(vb_config["backend"]["model_path"])
        if has_vb_ov and flat_mp and flat_mp != cfg_mp:
            raise ConfigError("model_path conflicts with vb_config_json backend.model_path")
        flat_sha = opt_str(init_flat, "model_sha256", "").lower()
        if flat_sha and (len(flat_sha) != 64 or any(c not in "0123456789abcdef" for c in flat_sha)):
            raise ConfigError("model_sha256 must be empty or 64 hex chars")
        cfg_sha = str(vb_config["backend"].get("model_sha256", "") or "").strip().lower()
        if flat_sha and cfg_sha and flat_sha != cfg_sha:
            raise ConfigError("model_sha256 conflicts with vb_config_json backend.model_sha256")
        effective_sha = flat_sha or cfg_sha
        if has_vb_ov:
            raw_lbl_dict = vb_config["app"]["options"].get("labels") or {}
        else:
            raw_lbl_dict = parse_json_field(init_flat.get("labels_json", ""), "labels_json", dict)
        explicit_labels = raw_lbl_dict if raw_lbl_dict else None
        extra_roots = [os.environ.get("APPMGR_MODELS_DIR", "/userdata/local/models")]

        if preloaded_path:
            if has_vb_ov:
                resolve_safe_model_path(cfg_mp, profile=profile, app_dir=app_dir, extra_roots=extra_roots)
                if os.path.basename(cfg_mp) != os.path.basename(preloaded_path):
                    raise ConfigError(f"configured model {cfg_mp!r} does not match preloaded model {preloaded_path!r}")
            if flat_mp:
                resolve_safe_model_path(flat_mp, profile=profile, app_dir=app_dir, extra_roots=extra_roots)
                if os.path.basename(flat_mp) != os.path.basename(preloaded_path):
                    raise ConfigError(f"model_path {flat_mp!r} conflicts with preloaded model {preloaded_path!r}")
            selected_path = preloaded_path
            logical_name = os.path.basename(cfg_mp if has_vb_ov else preloaded_path)
            manifest_classes = self._declared_model_classes()
            if manifest_classes:
                classes, catalog_sha = manifest_classes, ""
            else:
                classes, catalog_sha = resolve_catalog_model_classes(
                    selected_path, logical_name=logical_name, labels_override=explicit_labels, app_dir=app_dir,
                )
        else:
            cli_mp = self._cli_model_path.strip()
            explicit_specs: list[tuple[str, str]] = []
            if cli_mp:
                explicit_specs.append(("--model", cli_mp))
            if flat_mp:
                explicit_specs.append(("model_path", flat_mp))
            if has_vb_ov:
                explicit_specs.append(("vb_config_json backend.model_path", cfg_mp))
            if explicit_specs:
                resolved_pairs = [
                    (label, raw, resolve_safe_model_path(raw, profile=profile, app_dir=app_dir, extra_roots=extra_roots))
                    for label, raw in explicit_specs
                ]
                first_label, raw_model, selected_path = resolved_pairs[0]
                for other_label, other_raw, other_path in resolved_pairs[1:]:
                    if other_path != selected_path:
                        raise ConfigError(f"{first_label} {raw_model!r} conflicts with {other_label} {other_raw!r}")
            else:
                raw_model = ""
                selected_path = resolve_safe_model_path("", profile=profile, app_dir=app_dir, extra_roots=extra_roots)
            logical_name = os.path.basename(raw_model or PROFILE_DEFAULT_MODEL.get(profile, ""))
            classes, catalog_sha = resolve_catalog_model_classes(
                selected_path, logical_name=logical_name, labels_override=explicit_labels, app_dir=app_dir,
            )
        if effective_sha and catalog_sha and effective_sha != catalog_sha:
            raise ConfigError(f"model_sha256 {effective_sha} conflicts with catalog digest {catalog_sha} for {logical_name!r}")
        digest = verify_model_sha256(selected_path, effective_sha or catalog_sha)
        verify_profile_model_compatibility(vb_config, classes, logical_name)
        return selected_path, logical_name, list(classes), digest

    def setup(self, config: dict[str, Any]) -> None:
        super().setup(config)
        if not logging.getLogger().handlers:
            logging.basicConfig(level=logging.INFO, stream=sys.stdout)
        from kit import config as _cfg
        from kit.app import _ModelHandle
        app_dir = (self._rt.get("app_dir") if self._rt else None) or self._app_dir or _cfg.app_dir_of(self)
        net_size = int(self._pre_size or self.input_size)
        self._restart_raw = {}
        init_flat = self._flat_config(config)
        self._selected_model_classes, self._selected_model_logical, self._resolved_model_path = [], "", ""
        self._model_handle = None
        has_preloaded = len(self.models) > 0
        preloaded = self.models[0] if has_preloaded else None
        preloaded_path = preloaded.path if preloaded is not None else ""
        vb_config = build_vb_config(init_flat, model_path=preloaded_path, input_size=net_size)
        out_opts = vb_config["app"]["options"]["output"]
        profile_name = out_opts["profile"]
        model_path, logical_name, classes, digest = self._prepare_model_selection(
            init_flat, vb_config, app_dir, preloaded_path=preloaded_path,
        )
        if profile_name in ("parking_counting_v1", "parking_slots_v1"):
            preflight_parking_state(profile_name, out_opts, str(vb_config["streams"][0]["stream_id"]))
        # Validate native pipeline config BEFORE invoking _load_model(), owning pipe immediately for BaseException cleanup.
        pipe = VbPipeline(vb_config)
        self._pipeline = pipe
        try:
            if has_preloaded:
                handle = preloaded
            else:
                handle = _ModelHandle("det", model_path, self, self._load_model(model_path))
                self.models._register("det", handle, ("detect", "model", "first"))
            self._vb_config = vb_config
            self._selected_model_classes, self._selected_model_logical = classes, logical_name
            self._resolved_model_path, self._model_digest, self._model_handle = model_path, digest, handle
            self._stream_state, self._last_frame_mono = "reconnecting", None
            self._frame_times.clear()
            self._conf_override = None
            self._persisted_conf = float(self._vb_config["backend"]["score_threshold"])
            self._sync_from_vb_config(self._vb_config)
            self._restart_raw = {k: init_flat.get(k) for k in _RESTART_RAW_KEYS}
            self.model_frame = (
                "hw"
                if (profile_name in ("esk_hub_v1", "esk_device_v1", "edge_security_v1") or int(out_opts["preview_port"]) > 0)
                else "hw-direct"
            )
            self._profile = build_profile(
                profile_name, vb_config=self._vb_config, frame_store=self._frame_store,
                health_fn=self.health, fps_fn=self.measured_fps, stream_state_fn=self._current_stream_state,
                last_frame_mono_fn=lambda: self._last_frame_mono,
                on_set_conf=self._set_conf_threshold, model_id=_model_id(model_path, self._model_digest), app_version=APP_VERSION,
            )
            if (p_port := int(out_opts["preview_port"])) > 0:
                self._preview_server = start_preview_server(
                    self._frame_store, self.stream_id, out_opts["preview_bind"], p_port,
                    debug_fn=self.health, auth_token=out_opts["preview_token"],
                )
        except BaseException:
            self._pipeline = None
            pipe.close()
            raise

    def _current_stream_state(self) -> str:
        if self._stream_state == "stopped":
            return "stopped"
        if self._last_frame_mono is None:
            return "reconnecting"
        with self._cfg_lock:
            max_fps = float(((self._vb_config.get("streams") or [{}])[0].get("options") or {}).get("max_fps") or 0.0)
        stale_s = max(5.0, (2.0 / max_fps) if max_fps > 0.0 else 5.0)
        return "running" if (time.monotonic() - self._last_frame_mono) <= stale_s else "reconnecting"

    def _set_conf_threshold(self, _stream_id: str, value: float) -> bool:
        val = float(value)
        if not (0.0 <= val <= 1.0):
            return False
        with self._cfg_lock:
            self._conf_override = val
            self.confidence = self._vb_config["backend"]["score_threshold"] = val
        return True

    def measured_fps(self) -> float:
        if self._current_stream_state() != "running":
            return 0.0
        span = (self._frame_times[-1] - self._frame_times[0]) if len(self._frame_times) >= 2 else 0.0
        return 0.0 if span <= 0 else (len(self._frame_times) - 1) / span

    def health(self) -> dict[str, Any]:
        src = None if self._rt is None else self._rt.get("src")
        decode, fallback, preprocess = "sw", False, "unknown"
        if src is not None and hasattr(src, "_rga_decided") and hasattr(src, "_rga"):
            if not src._rga_decided:
                decode, fallback, preprocess = "sw", False, "unknown"
            elif src._rga is not None:
                lb_flags = ("direct_preprocess", "hw_roi", "hw_letterbox")
                if self.model_frame != "cpu" and all(hasattr(src, f) for f in lb_flags) and not any(getattr(src, f) for f in lb_flags):
                    decode, fallback, preprocess = "hw", True, "rga-full-rgb-cpu-letterbox"
                else:
                    decode, fallback, preprocess = "hw", False, "rga"
            else:
                decode = "sw"
                fallback = bool(getattr(src, "prefer_rga", False))
                preprocess = "opencv-fallback" if fallback else "opencv"
        elif src is not None:
            dp = getattr(src, "decode_path", None)
            if dp in ("hw", "sw"):
                decode, preprocess = dp, dp
            elif bool(getattr(src, "uses_dmabuf", False) or getattr(src, "dmabuf", False)):
                decode, preprocess = "hw", "dmabuf"
            else:
                decode, preprocess = "sw", "sw"
        return {
            "fps": round(self.measured_fps(), 2), "decode": decode,
            "backend": "rknn-scheduled", "fallback_active": fallback,
            "preprocess": preprocess,
        }

    def _maybe_reload(self) -> None:
        if not self._reload_flag:
            return
        self._reload_flag = False
        from kit import config as _cfg
        import json as _json
        try:
            app_dir = _cfg.app_dir_of(self)
            manifest = self._manifest if self._manifest is not None else _cfg.load_manifest(app_dir)
            canonical = os.path.join(_cfg.appdata_root(), _cfg.app_id_of_dir(app_dir, manifest), "config.json")
            legacy = os.path.join(app_dir, "config.json")
            raw_user: Any = {}
            for cand in (canonical, legacy):
                try:
                    with open(cand, encoding="utf-8") as fh:
                        raw_user = _json.load(fh)
                    break
                except FileNotFoundError:
                    continue
            if not isinstance(raw_user, dict):
                raise ConfigError(f"user config must be a JSON object, got {type(raw_user).__name__}")
            cfg = _cfg.flatten_schema(manifest)
            cfg.update(raw_user)
        except Exception as exc:
            LOG.error("config reload skipped (read failed: %s)", exc)
            return
        if not self._apply_validated_reload(cfg, explicit_confidence=("confidence" in raw_user and raw_user["confidence"] is not None)):
            return
        self.config, self._config_version = cfg, self._config_version + 1
        try:
            if self._params_bound:
                self._bind_params(cfg, live_only=True)
                with self._cfg_lock:
                    self.confidence = float(self._vb_config["backend"]["score_threshold"])
            if self._rt is not None:
                self._rt["sink"].on_config_reload(cfg)
        except Exception as exc:
            LOG.error("post-reload hook failed: %s", exc)

    def _check_restart_only_unchanged(self, flat: dict[str, Any], candidate: dict[str, Any]) -> None:
        cur, nxt = self._vb_config, candidate
        c_out, n_out = cur["app"]["options"]["output"], nxt["app"]["options"]["output"]
        c_s0, n_s0 = cur["streams"][0], nxt["streams"][0]
        checks = (
            ("device_id", cur["device_id"], nxt["device_id"]),
            ("backend.model_path", cur["backend"]["model_path"], nxt["backend"]["model_path"]),
            ("backend.model_sha256", cur["backend"]["model_sha256"], nxt["backend"]["model_sha256"]),
            ("tracker", cur["tracker"], nxt["tracker"]),
            ("mqtt", cur["mqtt"], nxt["mqtt"]),
            ("stream_id", c_s0["stream_id"], n_s0["stream_id"]),
            ("max_fps", c_s0["options"]["max_fps"], n_s0["options"]["max_fps"]),
            ("profile", c_out["profile"], n_out["profile"]),
            ("preview", (c_out["preview_port"], c_out["preview_bind"], c_out["preview_token"], c_out.get("preview_advertise_host", "")),
                        (n_out["preview_port"], n_out["preview_bind"], n_out["preview_token"], n_out.get("preview_advertise_host", ""))),
            ("restart_raw", self._restart_raw, {k: flat.get(k) for k in self._restart_raw}),
            ("analyzer_names", [a["name"] for a in c_s0["options"]["analyzers"]], [a["name"] for a in n_s0["options"]["analyzers"]]),
        )
        for name, a, b in checks:
            if a != b:
                raise ConfigError(f"restart-only field changed: {name}")

    def _apply_validated_reload(self, config: dict[str, Any], *, explicit_confidence: bool | None = None) -> bool:
        if not isinstance(config, dict):
            LOG.error("config reload rejected; expected dict, got %s", type(config).__name__)
            return False
        conf_explicit = ("confidence" in config and config["confidence"] is not None) if explicit_confidence is None else bool(explicit_confidence)
        with self._cfg_lock:
            model_path = self._vb_config.get("backend", {}).get("model_path", "")
            net_size = int(self._pre_size or self.input_size)
            try:
                flat = self._flat_config(config)
                if not conf_explicit:
                    flat["confidence"] = self._persisted_conf
                candidate = build_vb_config(flat, model_path=model_path, input_size=net_size)
                verify_profile_model_compatibility(candidate, self._declared_model_classes(), self._selected_model_logical or model_path)
                self._check_restart_only_unchanged(flat, candidate)
                raw_conf = float(candidate["backend"]["score_threshold"])
                next_persisted, next_override = self._persisted_conf, self._conf_override
                if not conf_explicit:
                    if next_override is not None:
                        candidate["backend"]["score_threshold"] = next_override
                elif next_override is not None and raw_conf == next_persisted:
                    candidate["backend"]["score_threshold"] = next_override
                else:
                    next_persisted, next_override = raw_conf, None
                cur_an, new_an = self._vb_config["streams"][0]["options"]["analyzers"], candidate["streams"][0]["options"]["analyzers"]
                changed = [(a, b) for a, b in zip(cur_an, new_an) if a["config"] != b["config"]]
                if self._pipeline is not None and changed:
                    if len(changed) == 1:
                        self._pipeline.reconfigure(changed[0][1]["name"], changed[0][1]["config"])
                    else:
                        new_pipe = VbPipeline(candidate)
                        old_pipe, self._pipeline = self._pipeline, new_pipe
                        old_pipe.close()
            except Exception as exc:
                LOG.error("config reload rejected; keeping active config: %s", exc)
                return False
            self._vb_config = candidate
            self._persisted_conf, self._conf_override = next_persisted, next_override
            self.confidence = float(candidate["backend"]["score_threshold"])
            self.iou = float(candidate["backend"]["nms_threshold"])
            profile = self._profile
        if profile is not None:
            profile.on_config_reload(candidate)
        return True

    on_config_reload = _apply_validated_reload

    def _emit_osd(self, osd: list[dict[str, Any]], ts: float, now_s: float) -> None:
        if (now_s - self._last_osd_ts) >= (1.0 / OSD_MAX_HZ):
            self._last_osd_ts = now_s
            extra: dict[str, Any] = {"stream_id": self.stream_id}
            render = self._render_block()
            budget_extra = dict(extra) if render is None else {**extra, "render": render}
            self.emit(events=[], results=cap_osd_payload(osd, envelope_extra=budget_extra), ts=ts, extra=extra)

    def _step_frame(self, frame: Any, seq: int) -> None:
        t0 = time.monotonic()
        self._last_frame_mono = t0
        self._frame_times.append(t0)
        if self.model_frame == "hw" and getattr(frame, "data", None) is not None:
            self._frame_store.put(frame.data)
        inp = self.pre(frame).data
        t_inf0 = time.perf_counter()
        handle = self._model_handle if self._model_handle is not None else self.models[0]
        outputs = handle.infer(inp)
        infer_ms = (time.perf_counter() - t_inf0) * 1000.0
        net_size = int(self._pre_size or self.input_size)
        geom = LetterboxGeom.fit(frame.w, frame.h, net_size, net_size, align=0)
        with self._cfg_lock:
            conf_thr = float(self._vb_config["backend"]["score_threshold"])
            iou_thr = float(self._vb_config["backend"]["nms_threshold"])
            classes_filter = self._vb_config["streams"][0]["options"]["classes_filter"] or None
            labels = dict(self._vb_config["app"]["options"]["labels"])
        raw_dets = decode_outputs(
            outputs, geom, conf_thr=conf_thr, iou_thr=iou_thr, classes_filter=classes_filter,
        )
        assert self._pipeline is not None and self._profile is not None
        wall_ms = now_ms()
        res = self._pipeline.step(
            seq=seq, wall_ms=float(wall_ms), t_mono_s=t0,
            src_w=frame.w, src_h=frame.h, model_w=net_size, model_h=net_size, align=0, detections=raw_dets,
        )
        tracks = [{**tr, "frame_norm": geom.model_norm_to_frame_norm(tr["cx"], tr["cy"], tr["w"], tr["h"])}
                  for tr in res.get("tracks", [])]
        dets = [{**d, "label": label_for(d["class_id"], labels)} for d in raw_dets]
        osd = [{"box": [(t["frame_norm"][0] - t["frame_norm"][2] * 0.5) * frame.w,
                        (t["frame_norm"][1] - t["frame_norm"][3] * 0.5) * frame.h,
                        (t["frame_norm"][0] + t["frame_norm"][2] * 0.5) * frame.w,
                        (t["frame_norm"][1] + t["frame_norm"][3] * 0.5) * frame.h],
                "cls": int(t["class_id"]), "cls_name": label_for(int(t["class_id"]), labels),
                "score": float(t["score"]), "track_id": int(t["track_id"])}
               for t in tracks if int(t.get("misses", 0)) == 0]
        ctx = FrameContext(
            frame_id=seq, src_w=frame.w, src_h=frame.h, wall_ms=wall_ms, t_mono_s=t0,
            inference_ms=infer_ms, pipeline_ms=(time.monotonic() - t0) * 1000.0,
            detections=dets, tracks=tracks, removed=list(res.get("removed", [])),
            events=list(res.get("events", [])), states=dict(res.get("states", {})),
            health=self.health(), frame_rgb=frame.data if self.model_frame == "hw" else None,
        )
        try:
            self._profile.emit_frame(ctx)
        except OSError as exc:
            LOG.error("profile emit failed (pending transitions retained): %s", exc)
        try:
            self._profile.publish_status_if_due()
        except OSError as exc:
            LOG.error("profile status failed: %s", exc)
        self._emit_osd(osd, float(frame.pts), t0)

    def _run_heartbeat(self) -> None:
        interval = max(0.25, min(1.0, float(self._vb_config["mqtt"].get("status_interval_s", 30.0)) / 4.0))
        while not self._hb_stop.wait(timeout=interval):
            profile = self._profile
            if profile is not None:
                try:
                    profile.publish_status_if_due()
                except Exception as exc:
                    LOG.warning("status heartbeat failed: %s", exc)

    def run(self) -> None:
        assert self._profile is not None
        self._profile.connect()
        self._hb_stop.clear()
        self._hb_thread = threading.Thread(target=self._run_heartbeat, daemon=True, name="vg-status-hb")
        self._hb_thread.start()
        self._stream_state, seq, last_step = "reconnecting", 0, -1e9
        try:
            for frame in self.frames():
                if self._stop or self._stop_flag:
                    break
                max_fps = float(self._vb_config["streams"][0]["options"]["max_fps"] or 0.0)
                if max_fps > 0.0 and (time.monotonic() - last_step) < (1.0 / max_fps):
                    continue
                last_step, seq = time.monotonic(), seq + 1
                self._step_frame(frame, seq)
        finally:
            self._stream_state = "stopped"
            self.finish()

    def finish(self) -> None:
        self._stream_state = "stopped"
        self._hb_stop.set()
        hb = self._hb_thread
        self._hb_thread = None
        if hb is not None and hb is not threading.current_thread():
            hb.join(timeout=1.0)
        profile, preview, pipe = self._profile, self._preview_server, self._pipeline
        self._profile = self._preview_server = self._pipeline = None
        for obj, meth in ((profile, "shutdown"), (preview, "shutdown"), (pipe, "close")):
            if obj is not None:
                try:
                    getattr(obj, meth)()
                except Exception as exc:
                    LOG.error("teardown %s.%s failed: %s", type(obj).__name__, meth, exc)
        super().finish()


if __name__ == "__main__":
    run_app(VisionGenericApp())
