#!/usr/bin/env python3
"""
generate_dataset_33kpt.py -- Distill BlazePose 33-keypoint pseudo labels into YOLO-Pose format.

Features:
1. Downloads open-source rehabilitation / athletic motion samples or processes an existing image folder.
2. Runs MediaPipe Pose (FullBody 33 Keypoints) to generate high-confidence keypoint coordinates.
3. Automatically computes bounding box [x_center, y_center, w, h] enclosing the subject with margin.
4. Generates standard YOLO-Pose annotations (1 target per line):
   0 <cx> <cy> <w> <h> <x1> <y1> <v1> ... <x33> <y33> <v33>
5. Outputs standard dataset yaml with 33-point keypoint layout and horizontal flip mapping.

BlazePose 33-Keypoint Topology:
 0: nose, 1: left_eye_inner, 2: left_eye, 3: left_eye_outer,
 4: right_eye_inner, 5: right_eye, 6: right_eye_outer,
 7: left_ear, 8: right_ear, 9: mouth_left, 10: mouth_right,
 11: left_shoulder, 12: right_shoulder, 13: left_elbow, 14: right_elbow,
 15: left_wrist, 16: right_wrist, 17: left_pinky, 18: right_pinky,
 19: left_index, 20: right_index, 21: left_thumb, 22: right_thumb,
 23: left_hip, 24: right_hip, 25: left_knee, 26: right_knee,
 27: left_ankle, 28: right_ankle, 29: left_heel, 30: right_heel,
 31: left_foot_index, 32: right_foot_index
"""
import argparse
import glob
import os
import shutil
import sys
from pathlib import Path
import cv2
import yaml

# Standard 33-point BlazePose horizontal flip mapping index
# Swaps left and right body joints on horizontal flip data augmentation
BLAZEPOSE_33_FLIP_IDX = [
    0,                                      # 0: nose
    4, 5, 6, 1, 2, 3,                       # 1-3 left eye <-> 4-6 right eye
    8, 7,                                   # 7 left ear <-> 8 right ear
    10, 9,                                  # 9 mouth left <-> 10 mouth right
    12, 11,                                 # 11 left shoulder <-> 12 right shoulder
    14, 13,                                 # 13 left elbow <-> 14 right elbow
    16, 15,                                 # 15 left wrist <-> 16 right wrist
    18, 17,                                 # 17 left pinky <-> 18 right pinky
    20, 19,                                 # 19 left index <-> 20 right index
    22, 21,                                 # 21 left thumb <-> 22 right thumb
    24, 23,                                 # 23 left hip <-> 24 right hip
    26, 25,                                 # 25 left knee <-> 26 right knee
    28, 27,                                 # 27 left ankle <-> 28 right ankle
    30, 29,                                 # 29 left heel <-> 30 right heel
    32, 31                                  # 31 left foot index <-> 32 right foot index
]


def get_pose_detector(min_detection_confidence: float = 0.5):
    import mediapipe as mp
    # 1. Try modern Tasks API (MediaPipe 1.x+)
    if hasattr(mp, "tasks"):
        from mediapipe.tasks import python
        from mediapipe.tasks.python import vision
        import urllib.request
        task_model = Path("/tmp/pose_landmarker_full.task")
        if not task_model.exists():
            url = "https://storage.googleapis.com/mediapipe-models/pose_landmarker/pose_landmarker_full/float16/latest/pose_landmarker_full.task"
            print(f"[distill] Downloading official pose_landmarker_full.task from Google CDN...", flush=True)
            urllib.request.urlretrieve(url, str(task_model))

        base_options = python.BaseOptions(model_asset_path=str(task_model))
        options = vision.PoseLandmarkerOptions(
            base_options=base_options,
            min_pose_detection_confidence=min_detection_confidence,
            output_segmentation_masks=False
        )
        detector = vision.PoseLandmarker.create_from_options(options)

        class ModernTaskWrapper:
            def __init__(self, det):
                self.det = det

            def process(self, rgb_img):
                mp_img = mp.Image(image_format=mp.ImageFormat.SRGB, data=rgb_img)
                res = self.det.detect(mp_img)
                if not res.pose_landmarks or len(res.pose_landmarks) == 0:
                    return None
                return res.pose_landmarks[0]

            def close(self):
                try:
                    self.det.close()
                except Exception:
                    pass

        return ModernTaskWrapper(detector)

    # 2. Try legacy solutions API
    elif hasattr(mp, "solutions") and hasattr(mp.solutions, "pose"):
        mp_pose = mp.solutions.pose
        legacy_detector = mp_pose.Pose(
            static_image_mode=True,
            model_complexity=2,
            enable_segmentation=False,
            min_detection_confidence=min_detection_confidence
        )

        class LegacyWrapper:
            def __init__(self, det):
                self.det = det

            def process(self, rgb_img):
                res = self.det.process(rgb_img)
                if not res or not res.pose_landmarks:
                    return None
                return res.pose_landmarks.landmark

            def close(self):
                self.det.close()

        return LegacyWrapper(legacy_detector)
    else:
        raise RuntimeError(f"Unrecognized mediapipe package layout: {dir(mp)}")


def distill_images(input_dir: Path, output_dir: Path, min_detection_confidence: float = 0.5):
    try:
        import mediapipe as mp
    except ImportError:
        print("[error] mediapipe is required: pip install mediapipe", file=sys.stderr)
        sys.exit(1)

    pose = get_pose_detector(min_detection_confidence)

    image_paths = sorted(
        glob.glob(str(input_dir / "**/*.jpg"), recursive=True) +
        glob.glob(str(input_dir / "**/*.png"), recursive=True) +
        glob.glob(str(input_dir / "**/*.jpeg"), recursive=True)
    )

    if not image_paths:
        print(f"[warn] No images found in {input_dir}", file=sys.stderr)
        return 0

    print(f"[distill] Found {len(image_paths)} images to process...")

    train_img_dir = output_dir / "images" / "train"
    val_img_dir = output_dir / "images" / "val"
    train_lbl_dir = output_dir / "labels" / "train"
    val_lbl_dir = output_dir / "labels" / "val"

    for d in [train_img_dir, val_img_dir, train_lbl_dir, val_lbl_dir]:
        d.mkdir(parents=True, exist_ok=True)

    success_count = 0

    for idx, img_path in enumerate(image_paths):
        bgr = cv2.imread(img_path)
        if bgr is None:
            continue
        h, w = bgr.shape[:2]
        rgb = cv2.cvtColor(bgr, cv2.COLOR_BGR2RGB)
        lms = pose.process(rgb)

        if not lms:
            continue

        xs = [lm.x for lm in lms]
        ys = [lm.y for lm in lms]

        # Bounding box with margin
        margin = 0.08
        min_x = max(0.0, min(xs) - margin)
        min_y = max(0.0, min(ys) - margin)
        max_x = min(1.0, max(xs) + margin)
        max_y = min(1.0, max(ys) + margin)

        bw = max_x - min_x
        bh = max_y - min_y
        cx = min_x + bw / 2.0
        cy = min_y + bh / 2.0

        if bw < 0.05 or bh < 0.05:
            continue

        # Format 33 keypoints: [x, y, v]
        kpt_parts = []
        for lm in lms:
            kx = min(1.0, max(0.0, lm.x))
            ky = min(1.0, max(0.0, lm.y))
            visibility = getattr(lm, "visibility", 1.0)
            v = 2 if (visibility is None or visibility > 0.5) else 1
            kpt_parts.extend([f"{kx:.6f}", f"{ky:.6f}", str(v)])

        lbl_line = f"0 {cx:.6f} {cy:.6f} {bw:.6f} {bh:.6f} " + " ".join(kpt_parts) + "\n"

        # 85% train, 15% val split
        is_val = (idx % 7 == 0)
        target_img_dir = val_img_dir if is_val else train_img_dir
        target_lbl_dir = val_lbl_dir if is_val else train_lbl_dir

        base_name = f"sample_{idx:06d}"
        cv2.imwrite(str(target_img_dir / f"{base_name}.jpg"), bgr)
        with open(target_lbl_dir / f"{base_name}.txt", "w", encoding="utf-8") as f:
            f.write(lbl_line)

        success_count += 1
        if (idx + 1) % 500 == 0:
            print(f"[distill] Progress: {idx + 1}/{len(image_paths)} (extracted: {success_count})")

    pose.close()
    print(f"[distill] Finished: {success_count} samples generated in {output_dir}")

    # Write yaml config
    yaml_dict = {
        "path": str(output_dir.resolve()),
        "train": "images/train",
        "val": "images/val",
        "kpt_shape": [33, 3],
        "flip_idx": BLAZEPOSE_33_FLIP_IDX,
        "names": {0: "person"}
    }
    yaml_file = output_dir / "rehab_33kpt.yaml"
    with open(yaml_file, "w", encoding="utf-8") as f:
        yaml.dump(yaml_dict, f, sort_keys=False)
    print(f"[distill] Config saved to {yaml_file}")

    return success_count


def main():
    parser = argparse.ArgumentParser(description="Generate YOLO-Pose 33-kpt dataset via BlazePose distillation")
    parser.add_argument("--input-dir", required=True, type=Path, help="Input directory containing raw images/frames")
    parser.add_argument("--output-dir", required=True, type=Path, help="Target YOLO-Pose dataset directory")
    parser.add_argument("--min-conf", type=float, default=0.5, help="MediaPipe Pose min detection confidence")
    args = parser.parse_args()

    distill_images(args.input_dir, args.output_dir, args.min_conf)


if __name__ == "__main__":
    main()
