# Rehab Posture Analysis

[中文](#中文)

Counts exercise repetitions, measures joint angles and draws the skeleton with a metrics panel over the live view. It
follows one person with MediaPipe Pose (33 points) on the reCamera Pro NPU. Video stays on the device.

**Status: tested on a reCamera Pro with injected video, not with the real camera.** Video files were fed into the
firmware's frame interface (`frame.sock`, 1280x720 NV12, 25-30 fps). The app ran at 17-19 fps. Image quality, exposure,
field of view and the capture rate of the camera are untested. A 30-minute run and a full reboot are still to be tested.

| Exercise | Counted when | Movement hints |
|---|---|---|
| Shoulder abduction | arm raised to 140 deg (configurable) and lowered | shrug, trunk leaning sideways |
| Bicep curl | elbow bent below 75 deg and straightened past 140 deg | elbow moving outwards, leaning back |
| Seated knee extension | knee straightened and lowered below 110 deg | extension stopping below 150 deg, leaning back |
| Squat / sit-to-stand | knee bent to 120 deg and straightened past 148 deg, measured in 3D | leaning too far forward (front and side view) |

## Setting up the camera

- One person at a time, within about 4 m, head and whole body in view.
- When several people are visible the app starts with the one who looks largest. If that person is briefly hidden the
  count is kept; after they leave, the next person starts from 0.
- Squats are counted from the front, side, back and at an angle. Shallow squats that keep the knee above about 120 deg
  are not counted; bending down to pick up a weight can be counted as a squat.
- Keep the camera roughly level: forward lean is measured against the vertical of the image.
- The app needs about 8 frames per second. Below that, set `debounce_frames` to 2.

Movement hints are for exercise guidance only, not for medical use. A slight shrug (shoulders tilted by less than about
25 deg) is usually missed. Raised heels, knees moving inwards and uneven legs in a squat are not reported.

## Output

One `rehab` event per frame: `exercise`, `reps`, `phase`, `status`, `valid`, `rom_deg`, `peak_rom_deg`, `score`,
`compensations`, `edge`. `edge` is true on the frame where the repetition count or the active hints change. The default
MQTT mapping publishes to `recamera/rehab-posture-analysis/state`. For squats `score` is
always null, and MQTT messages leave the key out; seen from behind, `status` is `COUNTING` and `compensations` is empty.

## Models and licence

Code: Apache-2.0. Models: MediaPipe Pose Landmarker (Full), Apache-2.0, converted to RKNN FP16 without retraining.
Source, checksums and model card are in [NOTICE](NOTICE). The model files are not in git and not published yet, so
`market/packaging/fetch_assets.py` cannot download them; pass a local directory to
`market/packaging/build.py --payload-root`.

## Tests

`uv run pytest apps/rehab-posture-analysis` from the repository root. The rules, decoding and person selection are
tested with synthetic poses and model outputs.

The app is maintained in a separate source repository and copied here file by file with a script that checks the two
copies are identical. Changes made here are carried back to that repository.

## 中文

对运动计次、测量关节角度，并在实时画面上叠加骨架和数据面板。使用 MediaPipe Pose（33 点）在 reCamera Pro 的 NPU 上跟踪一个人，视频不离开设备。

**已在 reCamera Pro 真机上用注入视频流测试，未经过真实相机。** 视频文件从固件取帧接口（`frame.sock`，1280×720 NV12，25–30 帧/秒）送入，应用实测 17–19 帧/秒。相机的画质、曝光、视角和取流帧率未测，连续 30 分钟运行和整机重启待测。

| 动作 | 计次条件 | 动作提示 |
|---|---|---|
| 肩外展 | 手臂抬到 140°（可配置）再放下 | 耸肩、躯干侧倾 |
| 屈肘弯举 | 肘弯到 75° 以下再伸到 140° 以上 | 肘外展、躯干后仰 |
| 坐姿伸膝 | 膝伸展后再放到 110° 以下 | 伸膝不到 150°、躯干后靠 |
| 深蹲与坐立 | 膝弯到 120° 再伸到 148° 以上，按三维角度 | 过度前倾（正面和侧面） |

- 一次跟踪一个人，约 4 米以内，头和全身都在画面里。多人时先选画面里最大的人；短暂被挡保留次数，离开后换人从 0 开始。
- 深蹲从正面、侧面、背面和斜侧面都能计次。膝角保持在约 120° 以上的浅蹲不计次；弯腰拿重物可能被算成一次。
- 相机要基本放平，前倾角度以画面的竖直方向为准。
- 深蹲的脚跟离地、膝内扣和左右不均不会提示。
- 需要约 8 帧/秒。低于这个帧率时，把 `debounce_frames` 设为 2。
- 动作提示仅供锻炼参考，不用于医疗。轻微耸肩（两肩倾斜小于约 25°）通常报不出来。
- MQTT 默认主题为 `recamera/rehab-posture-analysis/state`。
- 代码和模型均为 Apache-2.0，模型来源见 [NOTICE](NOTICE)。模型文件不在 git 里，也还没有发布。
