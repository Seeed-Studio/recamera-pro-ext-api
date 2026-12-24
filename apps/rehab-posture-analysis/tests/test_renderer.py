import builtins
import json
import math
import runpy
import sys
import unittest

_BASE = __file__.rsplit("/", 2)[0]
sys.path[:0] = [_BASE + "/rehab", _BASE]  # repo layout, packaged layout
from renderer import RehabGeometryRenderer


class RendererContractTests(unittest.TestCase):
    def setUp(self):
        self.r = RehabGeometryRenderer()
        self.points = {i: (100.0 + i * 4, 80.0 + i * 3) for i in (11, 12, 13, 14, 15, 16, 23, 24, 25, 26, 27, 28, 29, 30, 31, 32)}

    def test_blaze_topology_and_style(self):
        out = self.r.render_json({"topology": "blazepose33", "render_points": self.points, "compensations": {}}, (640, 480), "squat")
        self.assertLessEqual(len(out), 128)
        self.assertIn(out[0]["points"][0], ([144.0, 113.0], [148.0, 116.0]))

    def test_legacy_analyzer_points_are_coco_mapped(self):
        out = self.r.render_json({"valid_points": {5: (200, 100), 6: (240, 100), 11: (210, 260), 12: (230, 260)}, "compensations": {}}, (640, 480))
        self.assertTrue(any(p["id"] == "limb-shoulders" for p in out))

    def test_compensation_warning_and_rom(self):
        out = self.r.render_json({"topology": "blazepose33", "render_points": self.points, "compensations": {"knee_valgus": True}, "metrics": {"knee_angle_deg": 92}}, (640, 480), "squat")
        self.assertTrue(any(p.get("style", {}).get("color", "").lower() == "#ff1744" for p in out))
        self.assertTrue(any(p.get("id") in ("rom-l-label", "rom-r-label") for p in out))

    def test_invalid_and_empty_are_bounded(self):
        self.assertFalse(any(p.get("id", "").startswith("limb-") for p in self.r.render_json({}, (640, 480))))
        out = self.r.render_json({"topology": "blazepose33", "render_points": self.points, "compensations": {}}, (640, 480))
        self.assertLessEqual(len(out), 128)

    def test_arc_geometry_is_bounded_and_finite(self):
        out = self.r.render_json({"topology": "blazepose33", "render_points": self.points,
                                  "compensations": {}, "metrics": {"knee_angle_deg": 90}},
                                 (640, 480), "squat")
        for item in out:
            for x, y in item.get("points", []):
                self.assertTrue(math.isfinite(x) and math.isfinite(y))
                self.assertGreaterEqual(x, 0); self.assertLessEqual(x, 640)
                self.assertGreaterEqual(y, 0); self.assertLessEqual(y, 480)
        bad = dict(self.points); bad[25] = (float("nan"), 200)
        self.assertFalse(any(p.get("id") == "rom-l-label" for p in self.r.render_json(
            {"topology": "blazepose33", "render_points": bad}, (640, 480), "squat")))
        edge = dict(self.points); edge.update({23: (0, 0), 25: (0, 0), 27: (640, 480), 24: (640, 480), 26: (640, 480), 28: (0, 0)})
        bounded = self.r.render_json({"topology": "blazepose33", "render_points": edge}, (640, 480), "squat")
        self.assertTrue(all(math.isfinite(x) and math.isfinite(y) and 0 <= x <= 640 and 0 <= y <= 480
                            for item in bounded for x, y in item.get("points", [])))
        zero = dict(self.points); zero.update({23: (100, 100), 25: (100, 100), 27: (100, 100)})
        self.assertFalse(any(p.get("id") == "rom-l-label" for p in self.r.render_json(
            {"topology": "blazepose33", "render_points": zero}, (640, 480), "squat")))

    def test_bilateral_arcs_use_measured_sides_and_target_tick(self):
        p = dict(self.points)
        p.update({23: (100, 220), 25: (100, 300), 27: (170, 300),
                  24: (300, 220), 26: (300, 300), 28: (300, 380)})
        out = self.r.render_json({"topology": "blazepose33", "render_points": p,
                                  "compensations": {}, "metrics": {"knee_angle_deg": 120}},
                                 (640, 480), "squat")
        labels = {p["id"]: p.get("label", "") for p in out}
        self.assertIn("rom-l-label", labels); self.assertIn("rom-r-label", labels)
        self.assertIn("L 90°", labels["rom-l-label"])
        self.assertIn("R 180°", labels["rom-r-label"])
        self.assertTrue(any(p.get("id") == "rom-l-target" for p in out))
        self.assertTrue(any(p.get("id") == "rom-r-target" for p in out))

    def test_abduction_target_text_follows_configured_threshold(self):
        for target in (140.0, 150.0):
            out = self.r.render_json({"topology": "blazepose33", "render_points": self.points, "compensations": {},
                                      "exercise_result": {"metrics": {"peak_threshold_deg": target}}},
                                     (640, 480), "shoulder_abduction")
            labels = [p.get("label", "") for p in out if p.get("id") == "rom-l-label"]
            self.assertTrue(labels)
            self.assertIn(f"target ≥{target:g}°", labels[0])

    def test_warning_isolation_and_embedded_result_precedence(self):
        explicit = {"compensations": {"knee_valgus": False}, "valid": True, "status": "NORMAL", "score": 90}
        out = self.r.render_json({"topology": "blazepose33", "render_points": self.points,
                                  "compensations": {"knee_valgus": True}}, (640, 480), "squat",
                                 explicit)
        same = self.r.render_json({"topology": "blazepose33", "render_points": self.points,
                                   "compensations": {"knee_valgus": True}, "exercise_result": explicit},
                                  (640, 480), "squat")
        self.assertEqual(out, same)
        self.assertFalse(any(p.get("style", {}).get("color", "").lower() == "#ff1744" for p in out))
        out = self.r.render_json({"topology": "blazepose33", "render_points": self.points,
                                  "compensations": {"elbow_flare": True}}, (640, 480), "squat")
        warned = [p for p in out if p.get("id", "").startswith("limb-") and p.get("style", {}).get("color", "").lower() == "#ff1744"]
        self.assertTrue(warned); self.assertTrue(all(p["id"] in ("limb-arm-l", "limb-arm-r") for p in warned))

    def test_asymmetric_loading_warns_legs_only(self):
        out = self.r.render_json({"topology": "blazepose33", "render_points": self.points,
                                  "compensations": {"asymmetric_loading": True}}, (640, 480), "squat")
        warned = {p["id"] for p in out if p.get("id", "").startswith("limb-") and
                  p.get("style", {}).get("color", "").lower() == "#ff1744"}
        self.assertEqual(warned, {"limb-leg-l", "limb-leg-r"})

    def test_other_warnings_keep_their_limbs(self):
        for flag, limbs in (("knee_valgus", {"leg-l", "leg-r"}), ("heel_lift", {"foot-l", "foot-r"}),
                            ("trunk_lean", {"trunk-l", "trunk-r"}), ("shoulder_shrug", {"shoulders"})):
            out = self.r.render_json({"topology": "blazepose33", "render_points": self.points,
                                      "compensations": {flag: True}}, (640, 480), "squat")
            self.assertEqual({p["id"] for p in out if p["id"].startswith("limb-") and
                              p["style"]["color"].lower() == "#ff1744"}, {f"limb-{name}" for name in limbs})

    def test_hidden_joint_splits_the_limb(self):
        points = {i: p for i, p in self.points.items() if i != 13}
        ids = {p["id"] for p in self.r.render_json({"topology": "blazepose33", "render_points": points,
                                                    "compensations": {}}, (640, 480), "squat")}
        self.assertNotIn("limb-arm-l", ids)
        self.assertIn("limb-arm-r", ids)

    def test_phase_and_grade_boundaries_and_unknown(self):
        expected = {"initial": "READY", "abducting": "FLEXING", "flexing": "FLEXING",
                    "extending": "EXTENDING", "ascent": "RETURNING", "holding": "HOLDING"}
        for phase, phase_key in expected.items():
            out = self.r.render_json({"status": "NORMAL", "valid_points": {}, "compensations": {},
                                      "exercise_result": {"status": "NORMAL", "valid": True, "score": 90,
                                                           "phase": phase, "reps": 1}}, (640, 480), "knee_extension" if phase == "extending" else "shoulder_abduction")
            self.assertTrue(any(f"· {phase_key}" in p.get("label", "") for p in out))
        out = self.r.render_json({"status": "NORMAL", "valid_points": {}, "compensations": {},
                                  "exercise_result": {"status": "NORMAL", "valid": True, "score": 90,
                                                       "phase": "extending", "reps": 1}}, (640, 480), "bicep_curl")
        self.assertTrue(any("· RETURNING" in p.get("label", "") for p in out))
        for score, grade in ((90, "A"), (80, "B"), (70, "C"), (69.9, "D")):
            out = self.r.render_json({"status": "NORMAL", "valid_points": {}, "compensations": {},
                                      "exercise_result": {"status": "NORMAL", "valid": True, "score": score,
                                                           "phase": "holding", "reps": 2}}, (640, 480), "squat")
            self.assertTrue(any(f"Score: {score:.0f} / {grade}" in p.get("label", "") for p in out))
        out = self.r.render_json({"status": "UNKNOWN", "valid_points": {}, "compensations": {}}, (640, 480), "squat")
        self.assertTrue(any("Score: -- (UNKNOWN)" in p.get("label", "") for p in out))
        self.assertFalse(any("NONE (NORMAL)" in p.get("label", "") for p in out))

    def test_fallback_builder_matches_kit_shape(self):
        renderer_path = __import__("renderer").__file__
        original = builtins.__import__
        def blocked(name, *args, **kwargs):
            if name == "kit.geometry": raise ImportError("blocked for fallback parity")
            return original(name, *args, **kwargs)
        builtins.__import__ = blocked
        try:
            ns = runpy.run_path(renderer_path, run_name="renderer_fallback")
        finally:
            builtins.__import__ = original
        fallback = ns["RehabGeometryRenderer"]().render_json({"topology": "blazepose33", "render_points": self.points,
                                                                "compensations": {}}, (640, 480), "squat")
        kit = self.r.render_json({"topology": "blazepose33", "render_points": self.points,
                                  "compensations": {}}, (640, 480), "squat")
        self.assertEqual(json.dumps(fallback, sort_keys=True), json.dumps(kit, sort_keys=True))

    def test_geometry_budget(self):
        out = self.r.render_json({"topology": "blazepose33", "render_points": {i: (i * 10, i * 10) for i in range(33)},
                                  "compensations": {}}, (640, 480), "shoulder_abduction")
        self.assertLessEqual(len(out), 128)
        self.assertLessEqual(len(json.dumps(out).encode()), 64 * 1024)


if __name__ == "__main__":
    unittest.main()
