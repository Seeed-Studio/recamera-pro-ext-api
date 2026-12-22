#!/usr/bin/env python3
"""Prepare CLIP calibration images (224x224 center-crop, CLIP preprocessing) + dataset.txt.
Run with rknn-env python. Sources: cal/pub/*.jpg, cal/ok*.jpg (board frames), zoo dog.
"""
import glob, os, sys
import numpy as np
from PIL import Image

W = os.path.dirname(os.path.abspath(__file__))
OUT = os.path.join(W, "cal224"); os.makedirs(OUT, exist_ok=True)

def clip_preprocess(im: Image.Image) -> Image.Image:
    im = im.convert("RGB")
    w, h = im.size
    scale = 224 / min(w, h)
    nw, nh = round(w * scale), round(h * scale)
    im = im.resize((nw, nh), Image.BICUBIC)
    left = (nw - 224) // 2; top = (nh - 224) // 2
    return im.crop((left, top, left + 224, top + 224))

srcs = sorted(glob.glob(os.path.join(W, "cal/pub/*.jpg")))
srcs += sorted(glob.glob(os.path.join(W, "cal/board*.jpg")))
srcs += sorted(glob.glob(os.path.join(W, "cal/f2.jpg")))
paths = []
for i, p in enumerate(srcs):
    try:
        im = Image.open(p); im.load()
        q = clip_preprocess(im)
        op = os.path.join(OUT, f"c{i:03d}.jpg")
        q.save(op, quality=95)
        paths.append(op)
    except Exception as e:
        print("SKIP", p, str(e)[:60])
with open(os.path.join(W, "dataset.txt"), "w") as f:
    f.write("\n".join(paths) + "\n")
print("CAL_IMAGES", len(paths))
