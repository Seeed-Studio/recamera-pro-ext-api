"""Real libvb_algo_c.so ctypes parity tests (Golden Fixtures + buffer/reconfigure)."""
from __future__ import annotations

import json
import math
import os
import sys
from pathlib import Path

import pytest

APP_DIR = Path(__file__).resolve().parent
if str(APP_DIR) not in sys.path:
    sys.path.insert(0, str(APP_DIR))

from vb_algo_ctypes import VbAlgoError, VbPipeline, load_library


def _resolve_fixtures_dir() -> Path | None:
    if env_dir := os.environ.get("VB_FIXTURES_DIR"):
        return Path(env_dir)
    for candidate in (
        Path("/home/harvest/.config/orca/chat-scratch/vision-step3b/rv-src/contracts/fixtures/vb/analyzers"),
        Path("/home/harvest/.config/orca/chat-scratch/step2b-vision-generic/rv-src/contracts/fixtures/vb/analyzers"),
        Path("/home/harvest/project/retail-vision/contracts/fixtures/vb/analyzers"),
    ):
        if candidate.is_dir():
            return candidate
    return None


RV_FIXTURES = _resolve_fixtures_dir()


def _fixture_paths() -> list[Path]:
    if RV_FIXTURES is None or not RV_FIXTURES.is_dir():
        return []
    return sorted(
        p for p in RV_FIXTURES.glob("*.json")
        if p.name != "plugin_count.json" and not p.name.startswith(("text_vote_",))
    )


def _assert_events(got: list[dict], expect: list[dict]) -> None:
    assert len(got) == len(expect), f"got={got} expect={expect}"
    for g, e in zip(got, expect):
        assert g["seq"] == e["seq"]
        assert g["type"] == e["type"]
        assert g["track_id"] == e.get("track_id", 0)
        gf, ef = g["fields"], e["fields"]
        assert set(gf) == set(ef), f"got={gf} expect={ef}"
        for k, ev in ef.items():
            gv = gf[k]
            if isinstance(ev, list):
                assert len(gv) == len(ev), f"length mismatch: got={gv} expect={ev}"
                assert all(math.isclose(a, b, abs_tol=1e-6) for a, b in zip(gv, ev))
            elif isinstance(ev, (int, float)) and not isinstance(ev, bool):
                assert math.isclose(gv, ev, abs_tol=1e-6)
            else:
                assert gv == ev


@pytest.fixture(scope="module")
def lib():
    try:
        return load_library()
    except OSError as exc:
        pytest.skip(f"bundled libvb_algo_c.so unavailable on this host arch: {exc}")


def test_fixtures_present():
    if RV_FIXTURES is None:
        pytest.skip("retail-vision golden fixtures not present in this environment")
    assert _fixture_paths(), "expected golden fixtures for libvb_algo_c.so parity audit"


@pytest.mark.parametrize("fixture_path", _fixture_paths(), ids=lambda p: p.name)
def test_golden_fixtures_via_bundled_so(lib, fixture_path: Path):
    doc = json.loads(fixture_path.read_text(encoding="utf-8"))
    analyzer = doc["analyzer"]
    cfg = {
        "pretracked": True,
        "tracker": {"enabled": False},
        "analyzers": [{"name": analyzer, "config": doc.get("config", {})}],
    }
    if doc.get("expect_configure_error") is not None:
        with pytest.raises(VbAlgoError, match=doc["expect_configure_error"]):
            VbPipeline(cfg, lib=lib)
        return
    geom = doc.get("geom", {})
    reconf: dict[int, list[dict]] = {}
    for item in doc.get("reconfigure", []):
        reconf.setdefault(item["before_seq"], []).append(item)
    events: list[dict] = []
    with VbPipeline(cfg, lib=lib, initial_buf_size=32) as pipe:
        for f in doc["frames"]:
            seq, t = f["seq"], float(f.get("t", 0.0))
            for rc_item in reconf.get(seq, []):
                if want := rc_item.get("expect_error"):
                    with pytest.raises(VbAlgoError, match=want):
                        pipe.reconfigure(analyzer, rc_item["config"])
                else:
                    pipe.reconfigure(analyzer, rc_item["config"])
            dets = [
                {
                    "track_id": tj["track_id"], "cx": tj["cx"], "cy": tj["cy"],
                    "w": tj.get("w", 0.0), "h": tj.get("h", 0.0),
                    "score": tj.get("score", 0.0), "class_id": tj.get("class_id", 0),
                    "vx": tj.get("vx", 0.0), "vy": tj.get("vy", 0.0),
                    "hits": tj.get("hits", 1), "misses": tj.get("misses", 0),
                    "last_seen_s": float(tj.get("last_seen", t)),
                    "kpts": tj.get("kpts"),
                }
                for tj in f.get("tracks", [])
            ]
            res = pipe.step(
                seq=seq, wall_ms=t * 1000.0, t_mono_s=t,
                src_w=geom.get("src_w", 1000), src_h=geom.get("src_h", 1000),
                model_w=geom.get("model_w", 1000), model_h=geom.get("model_h", 1000),
                align=0 if geom.get("align", "center") == "center" else 1,
                detections=dets,
            )
            events.extend(res["events"])
            for rid in f.get("removed", []):
                events.extend(pipe.track_removed(rid, t)["events"])
    _assert_events(events, doc.get("expect_events", []))


def test_small_buffer_uses_last_result_without_double_step(lib):
    cfg = {
        "tracker": {"enabled": False},
        "analyzers": [{"name": "temporal_debounce", "config": {
            "window_size": 2, "min_hits": 2, "cooldown_s": 5.0,
        }}],
    }
    with VbPipeline(cfg, lib=lib, initial_buf_size=4) as pipe:
        res = pipe.step(
            seq=1, wall_ms=0.0, t_mono_s=0.0, src_w=640, src_h=640,
            model_w=640, model_h=640,
            detections=[{"cx": 0.5, "cy": 0.5, "w": 0.1, "h": 0.1, "score": 0.9, "class_id": 0}],
        )
        # Double-stepping would yield consecutive_hits=2 and active=True.
        assert res["states"]["temporal_debounce"] == {
            "active": False, "consecutive_hits": 1, "hits_in_window": 1,
        }
        assert pipe.last_result()["seq"] == 1


def test_invalid_reconfigure_keeps_old_state(lib):
    cfg = {
        "tracker": {"enabled": False},
        "analyzers": [{"name": "temporal_debounce", "config": {
            "window_size": 4, "min_hits": 2, "cooldown_s": 2.0,
        }}],
    }
    with VbPipeline(cfg, lib=lib) as pipe:
        pipe.step(
            seq=1, wall_ms=0.0, t_mono_s=0.0, src_w=640, src_h=640, model_w=640, model_h=640,
            detections=[{"cx": 0.5, "cy": 0.5, "w": 0.1, "h": 0.1, "score": 0.9, "class_id": 1}],
        )
        with pytest.raises(VbAlgoError):
            pipe.reconfigure("temporal_debounce", {"window_size": 2, "min_hits": 5})
        res = pipe.step(
            seq=2, wall_ms=100.0, t_mono_s=0.1, src_w=640, src_h=640, model_w=640, model_h=640,
            detections=[{"cx": 0.5, "cy": 0.5, "w": 0.1, "h": 0.1, "score": 0.9, "class_id": 1}],
        )
        assert res["states"]["temporal_debounce"]["active"] is True


def test_negative_track_id_rejected(lib):
    cfg = {"pretracked": True, "tracker": {"enabled": False}, "analyzers": []}
    with VbPipeline(cfg, lib=lib) as pipe:
        with pytest.raises(VbAlgoError, match="track_id"):
            pipe.step(
                seq=1, wall_ms=0.0, t_mono_s=0.0, src_w=640, src_h=640, model_w=640, model_h=640,
                detections=[{"track_id": -1, "cx": 0.5, "cy": 0.5, "w": 0.1, "h": 0.1, "score": 0.9, "class_id": 0}],
            )
        with pytest.raises(VbAlgoError, match="track_id"):
            pipe.track_removed(-1, 1.0)
        for bad_kw, msg in (
            ({"align": 256}, "align"),
            ({"src_w": 4294967936}, "src_w"),
        ):
            kw = {"seq": 1, "wall_ms": 0.0, "t_mono_s": 0.0, "src_w": 640, "src_h": 640, "model_w": 640, "model_h": 640, **bad_kw}
            with pytest.raises(VbAlgoError, match=msg):
                pipe.step(**kw)
        with pytest.raises(VbAlgoError, match="class_id"):
            pipe.step(
                seq=1, wall_ms=0.0, t_mono_s=0.0, src_w=640, src_h=640, model_w=640, model_h=640,
                detections=[{"track_id": 1, "cx": 0.5, "cy": 0.5, "w": 0.1, "h": 0.1, "score": 0.9, "class_id": 4294967296}],
            )
