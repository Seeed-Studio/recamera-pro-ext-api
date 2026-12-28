"""Unit and app-integration tests for OpenCV Zoo YuNet-640 12-tensor face detection."""
from __future__ import annotations

import math
import unittest
from types import SimpleNamespace

import numpy as np

from kit.runtime.postprocess import face_detect


def _make_empty_yunet_outputs(input_size: int = 640):
    """Build verified RV1126B RKNN 12-tensor YuNet output layout (1, N_s, C)."""
    strides = (8, 16, 32)
    cls_list = [np.zeros((1, (input_size // s) ** 2, 1), dtype=np.float32) for s in strides]
    obj_list = [np.zeros((1, (input_size // s) ** 2, 1), dtype=np.float32) for s in strides]
    bbox_list = [np.zeros((1, (input_size // s) ** 2, 4), dtype=np.float32) for s in strides]
    kps_list = [np.zeros((1, (input_size // s) ** 2, 10), dtype=np.float32) for s in strides]
    return cls_list + obj_list + bbox_list + kps_list


class TestYuNetPostprocess(unittest.TestCase):
    def test_empty_outputs_return_empty_list(self):
        outs = _make_empty_yunet_outputs(640)
        info = SimpleNamespace(scale=1.0, pad_w=0.0, pad_h=0.0, orig_w=640, orig_h=640)
        self.assertEqual(face_detect.postprocess(outs, info, conf_thres=0.4), [])

    def test_single_face_decode_and_realistic_1280x720_unletterbox(self):
        outs = _make_empty_yunet_outputs(640)
        # 1280x720 -> 640x640 letterbox: scale=0.5, pad_w=0, pad_h=140 (valid y in [140, 500])
        # Stride 16 (index 1), grid 40x40, cell (row=20, col=20) -> center (328, 328)
        gw = 40
        cell = 20 * gw + 20
        outs[1][0, cell, 0] = 0.81   # cls_16
        outs[4][0, cell, 0] = 1.00   # obj_16 -> score = sqrt(0.81) = 0.90
        outs[7][0, cell, :] = [0.5, 0.5, math.log(4.0), math.log(5.0)]
        # cx=328, cy=328, w=64, h=80 -> [296, 288, 360, 368]
        info = SimpleNamespace(scale=0.5, pad_w=0.0, pad_h=140.0, orig_w=1280, orig_h=720)
        res = face_detect.postprocess(outs, info, conf_thres=0.5, iou_thres=0.45)
        self.assertEqual(len(res), 1)
        self.assertAlmostEqual(res[0]["score"], 0.9, places=4)
        # Un-letterboxed: x1=592, y1=(288-140)/0.5=296, x2=720, y2=(368-140)/0.5=456
        self.assertEqual(res[0]["box"], [592.0, 296.0, 720.0, 456.0])

    def test_stride8_horizontal_pad_and_boundary_clipping(self):
        outs = _make_empty_yunet_outputs(640)
        # Portrait 360x640 -> 640x640 letterbox: scale=1.0, pad_w=140, pad_h=0
        # Stride 8 (index 0), grid 80x80, cell (row=2, col=18) -> cx=144, cy=16, w=32, h=48
        gw = 80
        cell = 2 * gw + 18
        outs[0][0, cell, 0] = 0.64
        outs[3][0, cell, 0] = 1.00  # score = 0.80
        outs[6][0, cell, :] = [0.0, 0.0, math.log(4.0), math.log(6.0)]
        info = SimpleNamespace(scale=1.0, pad_w=140.0, pad_h=0.0, orig_w=360, orig_h=640)
        res = face_detect.postprocess(outs, info, conf_thres=0.5, iou_thres=0.45)
        self.assertEqual(len(res), 1)
        # x1=128-140 -> clipped to 0.0; y1=16-24 -> clipped to 0.0
        self.assertEqual(res[0]["box"], [0.0, 0.0, 20.0, 40.0])

    def test_multiple_faces_sorted_descending_and_threshold_boundary(self):
        outs = _make_empty_yunet_outputs(640)
        # Face 1 (lower score 0.60, at stride 16 left)
        c1 = 15 * 40 + 10
        outs[1][0, c1, 0] = 0.36
        outs[4][0, c1, 0] = 1.00
        outs[7][0, c1, :] = [0.0, 0.0, math.log(4.0), math.log(4.0)]
        # Face 2 (higher score 0.90, at stride 32 right)
        c2 = 10 * 20 + 15
        outs[2][0, c2, 0] = 0.81
        outs[5][0, c2, 0] = 1.00
        outs[8][0, c2, :] = [0.0, 0.0, math.log(3.0), math.log(3.0)]
        # Face 3 (below threshold 0.49)
        c3 = 5 * 20 + 5
        outs[2][0, c3, 0] = 0.2401
        outs[5][0, c3, 0] = 1.00
        outs[8][0, c3, :] = [0.0, 0.0, math.log(3.0), math.log(3.0)]
        info = SimpleNamespace(scale=1.0, pad_w=0.0, pad_h=0.0, orig_w=640, orig_h=640)
        res = face_detect.postprocess(outs, info, conf_thres=0.5, iou_thres=0.45)
        self.assertEqual(len(res), 2)
        self.assertGreater(res[0]["score"], res[1]["score"])
        self.assertAlmostEqual(res[0]["score"], 0.9, places=4)
        self.assertAlmostEqual(res[1]["score"], 0.6, places=4)

    def test_nms_suppresses_duplicate_across_strides(self):
        outs = _make_empty_yunet_outputs(640)
        c16 = 20 * 40 + 20
        outs[1][0, c16, 0] = 0.95
        outs[4][0, c16, 0] = 0.95
        outs[7][0, c16, :] = [0.0, 0.0, math.log(6.0), math.log(6.0)]
        c32 = 10 * 20 + 10
        outs[2][0, c32, 0] = 0.70
        outs[5][0, c32, 0] = 0.70
        outs[8][0, c32, :] = [0.0, 0.0, math.log(3.0), math.log(3.0)]
        info = SimpleNamespace(scale=1.0, pad_w=0.0, pad_h=0.0, orig_w=640, orig_h=640)
        res = face_detect.postprocess(outs, info, conf_thres=0.4, iou_thres=0.45)
        self.assertEqual(len(res), 1)
        self.assertAlmostEqual(res[0]["score"], 0.95, places=4)

    def test_rejects_wrong_tensor_count_and_channel_first_layout(self):
        info = SimpleNamespace(scale=1.0, pad_w=0.0, pad_h=0.0, orig_w=640, orig_h=640)
        with self.assertRaises(ValueError):
            face_detect.postprocess_yunet([np.zeros((1, 4))], info)

        # Channel-first bbox_8 (1, 4, 6400) must raise rather than silently corrupt coords
        outs = _make_empty_yunet_outputs(640)
        outs[6] = np.zeros((1, 4, 6400), dtype=np.float32)
        with self.assertRaises(ValueError):
            face_detect.postprocess(outs, info, conf_thres=0.4)

    def test_yunet_12_tensor_integration_with_face_analysis_and_facemesh_apps(self):
        """Exercise both Pro apps end-to-end with verified 12-tensor YuNet outputs."""
        import importlib.util
        import os

        repo = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
        outs = _make_empty_yunet_outputs(640)
        cell = 20 * 40 + 20
        outs[1][0, cell, 0] = 0.90
        outs[4][0, cell, 0] = 0.90
        outs[7][0, cell, :] = [0.0, 0.0, math.log(10.0), math.log(10.0)]

        class _FakeDet:
            id = "yunet_face_640_fp16"
            def infer(self, _x):
                return outs

        class _FakeFairFace:
            id = "fairface_fp16"
            def infer(self, _roi):
                v = np.zeros((1, 18), dtype=np.float32)
                v[0, 0] = 4.0; v[0, 7] = 4.0; v[0, 12] = 4.0
                return [v]

        class _FakeLmk:
            id = "face_landmark_fp16"
            def infer(self, _roi):
                pts = np.full((1, 1, 1, 1404), 96.0, dtype=np.float32)
                return [pts, np.array([[[[6.0]]]], dtype=np.float32)]

        # 1. FaceAnalysisApp with 12-tensor YuNet + FairFace
        spec = importlib.util.spec_from_file_location(
            "_int_face_analysis", os.path.join(repo, "apps", "face-analysis", "app.py")
        )
        fa_mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(fa_mod)
        fa = fa_mod.FaceAnalysisApp()
        fa.models = SimpleNamespace(det=_FakeDet())
        fa.models = type("_Reg", (), {
            "det": _FakeDet(),
            "__getitem__": lambda self, k: _FakeFairFace() if k == fa_mod.FF_ID else None,
        })()
        fa.setup({})
        emitted_fa = []
        frame = SimpleNamespace(data=np.zeros((720, 1280, 3), dtype=np.uint8), w=1280, h=720, pts=1.0)
        fa.frames = lambda: iter([frame])
        fa.pre = lambda f: SimpleNamespace(
            data=np.zeros((640, 640, 3), dtype=np.uint8),
            info=SimpleNamespace(scale=0.5, pad_w=0.0, pad_h=140.0, orig_w=1280, orig_h=720),
        )
        fa.crop_roi_hw = lambda f, box, sz, pad: (np.zeros((sz, sz, 3), dtype=np.uint8), (0, 0, 1, 1))
        fa.emit = lambda evs, pts, results=None: emitted_fa.append((evs, results))
        fa.run()
        self.assertEqual(len(emitted_fa), 1)
        self.assertEqual(len(emitted_fa[0][1]), 1)
        self.assertEqual(emitted_fa[0][1][0]["gender"], "Male")
        self.assertNotIn("emotion", emitted_fa[0][1][0])

        # 2. FacemeshReaderApp with 12-tensor YuNet + FaceMesh
        spec2 = importlib.util.spec_from_file_location(
            "_int_facemesh", os.path.join(repo, "apps", "facemesh-reader", "app.py")
        )
        fm_mod = importlib.util.module_from_spec(spec2)
        spec2.loader.exec_module(fm_mod)
        fm = fm_mod.FacemeshReaderApp()
        fm.iou = 0.45
        fm.models = SimpleNamespace(det=_FakeDet(), lmk=_FakeLmk())
        fm.setup({})
        emitted_fm = []
        fm.frames = lambda: iter([frame])
        fm.pre = fa.pre
        fm.emit = lambda evs, pts, results=None: emitted_fm.append((evs, results))
        fm.run()
        self.assertEqual(len(emitted_fm), 1)
        self.assertEqual(len(emitted_fm[0][1]), 1)
        self.assertEqual(emitted_fm[0][1][0]["landmark_count"], 468)


if __name__ == "__main__":
    unittest.main()
