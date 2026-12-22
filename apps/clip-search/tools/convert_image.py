#!/usr/bin/env python3
"""Convert CLIP image tower ONNX -> RKNN for rv1126b.
Usage: python convert_image.py int8|fp16 [output_path]
INT8 uses dataset.txt calibration (224x224 CLIP-preprocessed jpgs).
"""
import sys, os
import numpy as np
from rknn.api import RKNN

W = os.path.dirname(os.path.abspath(__file__))
mode = sys.argv[1] if len(sys.argv) > 1 else "int8"
out = sys.argv[2] if len(sys.argv) > 2 else os.path.join(W, f"models/clip_images_{mode}.rknn")
onnx_path = os.path.join(W, "models/clip_images.onnx")

rknn = RKNN(verbose=False)
rknn.config(target_platform="rv1126b",
            mean_values=[[0.48145466*255, 0.4578275*255, 0.40821073*255]],
            std_values=[[0.26862954*255, 0.26130258*255, 0.27577711*255]])
print("--> load onnx", flush=True)
ret = rknn.load_onnx(model=onnx_path, inputs=["pixel_values"],
                     input_size_list=[[1, 3, 224, 224]])
assert ret == 0, f"load failed {ret}"
print("--> build quant=%s" % (mode == "int8"), flush=True)
if mode == "int8":
    ret = rknn.build(do_quantization=True, dataset=os.path.join(W, "dataset.txt"))
else:
    ret = rknn.build(do_quantization=False)
assert ret == 0, f"build failed {ret}"
print("--> export", flush=True)
ret = rknn.export_rknn(out)
assert ret == 0, f"export failed {ret}"
rknn.release()
print("EXPORTED", out, os.path.getsize(out), flush=True)
