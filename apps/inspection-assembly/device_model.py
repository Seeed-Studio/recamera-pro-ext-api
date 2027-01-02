"""选择要运行的模型：不选、随包的演示模型，或应用中心登记过的模型。

应用中心把上传的模型登记在自己的目录里，每个都带一份说明（`model.json`）：
输入尺寸、类别、输出格式、来源 ONNX 的哈希。这里只接受本仓库转换脚本
（edge-inspection-assembly 的 `platforms/rknn`）导出的格式：RGB 输入，
解码写在模型里，一个 [1, N, 5 + 类别数] 的输出。
"""
from __future__ import annotations

import re
from dataclasses import dataclass


class ModelError(ValueError):
    """配置里的模型不能用。消息会出现在应用日志里。"""


@dataclass(frozen=True)
class DeviceModel:
    path: str
    classes: tuple[str, ...]
    size: int
    onnx_sha256: str
    model_id: str = ""
    sha256: str = ""        # 应用中心登记时算的哈希；随包模型留空
    decoded: bool = False   # True：输入 RGB，输出已经是像素坐标


#: 用户还没有选模型。应用照常启动，方便对准镜头，但不判定。
NO_MODEL = DeviceModel(path="", classes=("none",), size=640, onnx_sha256="")


class NoModel:
    """`NO_MODEL` 的检测器。`no_result` 让 core 直接给「没有结果」，不会调用 `detect()`。"""

    accelerator = "rknn"
    no_result = "no model, see app card"     # 要能在画面顶上写完整；步骤写在应用说明里

    def warmup(self, iterations: int = 1) -> None:
        pass

    def close(self) -> None:
        pass


def is_registered(app_id: str, model_id: str) -> bool:
    from appmgr.workflow_model_contract import bindings

    return any(item["model_id"] == model_id for item in bindings(app_id))


def registered_model(app_id: str, model_id: str) -> DeviceModel:
    """按 ID 取一个登记过的模型。文件会重新算一次哈希。"""
    from appmgr.workflow_model_contract import bindings

    found = next((item for item in bindings(app_id, verify=True)
                  if item["model_id"] == model_id), None)
    if found is None:
        raise ModelError(
            f"model {model_id!r} is not registered on this camera. "
            f"设备上没有登记模型 {model_id!r}。")
    return describe(found)


def describe(item: dict) -> DeviceModel:
    meta = item["metadata"]
    post, outputs = meta["postprocess"], meta["outputs"]
    expected = {"kind": "yolo-decoded", "box_format": "xywh",
                "objectness": True, "scores": "probabilities"}
    if (any(post.get(key) != value for key, value in expected.items())
            or len(outputs) != 1 or outputs[0].get("layout") != "BNC"):
        raise ModelError(
            f"model {item['model_id']!r} has another output format. Convert it with "
            f"the script of this app. 模型输出格式不符，请用本应用的转换脚本重新转换。")
    onnx_sha256 = str(meta.get("onnx_sha256", ""))
    if not re.fullmatch(r"[0-9a-f]{64}", onnx_sha256):
        # 每条事件都要带它；缺了会被契约校验拒发。
        raise ModelError(
            f"the description of model {item['model_id']!r} has no onnx_sha256. "
            f"模型说明里缺少 onnx_sha256。")
    return DeviceModel(
        path=item["path"], classes=tuple(meta["labels"]),
        size=meta["input"]["shape"][1], onnx_sha256=onnx_sha256,
        model_id=item["model_id"], sha256=item["sha256"], decoded=True)
