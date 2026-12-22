# clip-search models (provenance & reproduction)

The `.rknn` files are gitignored (GitHub 100MB limit; image tower FP16 is 187MB).
They ship inside the app package tarball (`market/packaging/dist/clip-search-*.tar.gz`).
For CI/publish builds, `market/packaging/fetch_assets.py` resolves them via the
pinned `x-url` + `sha256` declared on the manifest artifacts:

- `clip_images_fp16.rknn` → GitHub release asset
  `xr686/recamera-pro-ext-api` tag `clip-search-models-v1`
  (sha256 `d63df03b4aef18b9457ee5e804360535c49aab80e4bce22bb2bede95ae1e2c0b`).
- `clip_v21.rknn` → the same Seeed-hosted file used by `open-vocabulary`
  (`files.seeedstudio.com/Solution/models/yolo-world/clip_v21.rknn`,
  sha256 `29362861b0f871bd3796960459132c3ec2ba82a4e94eb28b16c9d3fda2570287`).

Convert them as follows to reproduce.

## image_encoder — `clip_images_fp16.rknn` (187,166,590 B)
- Source: airockchip/rknn_model_zoo `examples/clip/model/clip_images.onnx`
  (CLIP ViT-B/32 image tower, openai/clip-vit-base-patch32), 351,779,834 B ONNX FP32.
- Convert: rknn-toolkit2 **2.3.2**, target_platform **rv1126b**,
  mean=[0.48145466,0.4578275,0.40821073]*255, std=[0.26862954,0.26130258,0.27577711]*255,
  inputs=['pixel_values'] input_size_list=[[1,3,224,224]], **do_quantization=False (FP16)**.
- INT8 was tried (35-image calibration: board frames + public photos) but cosine vs
  ONNX FP32 dropped to 0.80 mean / 0.66 min → rejected. FP16 cosine 1.0000 / min 0.9999.
- Native input float32 NCHW; runtime accepts uint8 NHWC (mean/std baked in).
- sha256: see release.lock.json / files.sha256 in the package.

## text_encoder — `clip_v21.rknn` (129,545,073 B)
- Reused from the firmware `open-vocabulary` app (same CLIP ViT-B/32 text tower,
  converted from zoo `clip_text.onnx`, FP16). Native input int64 token ids (1,20).
- Verified: 10 English queries cosine vs ONNX FP32 = 1.0000 (all).
- **manifest models entry MUST omit the `input` field** so inferenced keeps the
  ctypes→RKNNLite fall-back path for this int64 graph (see REPORT §5.2).

## tokenizer/
- `vocab.json` (862,328 B) + `merges.txt` (524,657 B): CLIP BPE tables (openai).
- Pure-python tokenizer in `clip_tokenizer.py` (ftfy + wcwidth wheels), no transformers.

## Reproduction script
See `tools/convert_image.py` (run with rknn-toolkit2 2.3.2 env, onnx==1.15.0).
Calibration images for INT8 experiments: board captures + public photos (224x224 CLIP crop).
