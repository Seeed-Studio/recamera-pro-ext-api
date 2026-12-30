"""System-owned, immutable Workflow model bindings (never manifest overrides)."""
import hashlib
import json
import math
import os
import re
import stat
from pathlib import Path

from . import paths

MAX_MODEL = 256 * 1024 * 1024
MAX_MODELS = 4


def root():
    return Path(paths.APPMGR_DIR) / "workflow-models"


def private_directory(path):
    path = Path(path)
    base = root()
    base.mkdir(parents=True, exist_ok=True, mode=0o700)
    current = base
    for part in ("", *path.relative_to(base).parts):
        if part:
            current = current / part
            current.mkdir(exist_ok=True, mode=0o700)
        info = current.lstat()
        if not stat.S_ISDIR(info.st_mode) or info.st_uid != os.getuid() or info.st_mode & 0o022:
            raise ValueError("Untrusted model asset directory")


def read_json(path):
    fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    with os.fdopen(fd, "rb") as stream:
        info = os.fstat(stream.fileno())
        if not stat.S_ISREG(info.st_mode) or info.st_size > 256 * 1024:
            raise ValueError("Invalid model registry document")
        return json.loads(stream.read(256 * 1024 + 1))


def atomic_json(path, value):
    path = Path(path)
    if path.is_relative_to(root()):
        private_directory(path.parent)
    else:
        path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    temporary = path.with_suffix(".tmp")
    fd = os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_TRUNC | os.O_NOFOLLOW, 0o600)
    with os.fdopen(fd, "w") as stream:
        json.dump(value, stream, ensure_ascii=True, allow_nan=False)
        stream.flush()
        os.fsync(stream.fileno())
    os.replace(temporary, path)
    fd = os.open(path.parent, os.O_RDONLY | os.O_DIRECTORY)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def model_id(value):
    if (not isinstance(value, str) or len(value) > 160
            or not re.fullmatch(r"[A-Za-z0-9_-]+(?:/[A-Za-z0-9_.-]+)*", value)
            or any(p in {".", ".."} for p in value.split("/"))):
        raise ValueError("Invalid Workflow model ID")
    return value


SUPPORTED_TASKS = frozenset({
    "object-detection",
    "instance-segmentation",
    "classification",
    "keypoint-detection",
})


def metadata(value):
    """Validate the supported edge decoder contract without loading ML libraries.

    RKNN target/runtime and actual output shapes still require the supervised
    application's first inference. A registered package is pending until then.
    """
    value = json.loads(json.dumps(value, allow_nan=False))
    if not isinstance(value, dict):
        raise ValueError("Model configuration must be a JSON object")
    model_id(value.get("model_id"))
    task = value.get("task")
    if any(value.get(k) != v for k, v in {
        "schema_version": 1, "platform": "rv1126b", "format": "rknn",
    }.items()) or type(value.get("schema_version")) is not int or task not in SUPPORTED_TASKS:
        raise ValueError("Require schema 1 RV1126B RKNN supported task configuration")
    labels = value.get("labels")
    if not isinstance(labels, list) or not 1 <= len(labels) <= 1000 or any(
        not isinstance(x, str) or not x or len(x) > 256 for x in labels
    ):
        raise ValueError("Provide the model's class names in their original order")
    inp, outputs, post = value.get("input"), value.get("outputs"), value.get("postprocess")
    if not isinstance(inp, dict) or not isinstance(outputs, list) or not 1 <= len(outputs) <= 12:
        raise ValueError("Provide input and output tensor configuration")
    for tensor in [inp] + outputs:
        if not isinstance(tensor, dict) or not isinstance(tensor.get("name"), str) or not tensor["name"]:
            raise ValueError("Invalid tensor name")
        shape = tensor.get("shape")
        if not isinstance(shape, list) or not shape or any(type(x) is not int or x <= 0 for x in shape):
            raise ValueError("Tensor shapes must be fixed positive integers")
    shape = inp["shape"]
    resize_mode = inp.get("resize_mode", "letterbox")
    allowed_resize = {"letterbox", "stretch", "center-crop"}
    if resize_mode not in allowed_resize:
        raise ValueError("Unsupported input resize_mode")
    padding = inp.get("padding_value", 114 if resize_mode == "letterbox" else None)
    if resize_mode == "letterbox":
        if type(padding) is not int or not 0 <= padding <= 255:
            raise ValueError("Invalid letterbox padding value")
    elif padding is not None and (type(padding) is not int or not 0 <= padding <= 255):
        raise ValueError("Invalid input padding value")
    if (len(shape) != 4 or shape[0] != 1 or shape[1] != shape[2] or shape[3] != 3
            or shape[1] > 1280 or any(inp.get(k) != v for k, v in {
                "dtype": "uint8", "layout": "NHWC", "color_format": "RGB", "normalization": "baked"
            }.items())):
        raise ValueError("Require square batch-1 NHWC RGB uint8 input, normalization baked into RKNN")
    if len({o["name"] for o in outputs}) != len(outputs) or any(o.get("dtype") != "float32" for o in outputs):
        raise ValueError("Require unique float32 output tensors")
    if sum(math.prod(o["shape"]) * 4 for o in outputs) > 64 * 1024 * 1024:
        raise ValueError("Output tensors exceed 64 MiB")
    if not isinstance(post, dict) or post.get("scores") not in {"logits", "probabilities"}:
        raise ValueError("Specify whether output scores are logits or probabilities")
    kind = post.get("kind")
    end2end_kinds = {"yolo-end2end", "yolo-seg-end2end", "yolo-pose-end2end"}
    nms = post.get("nms", kind not in (end2end_kinds | {"classification"}))
    if type(nms) is not bool or (kind in (end2end_kinds | {"classification"}) and nms):
        raise ValueError("NMS must be boolean and disabled for end-to-end or classification outputs")
    topk = post.get("topk", 300)
    if type(topk) is not int or not 1 <= topk <= 1000:
        raise ValueError("End-to-end topk must be an integer in 1..1000")
    if "topk" in post and (nms or kind not in {"yolo-distance", "yolo-dfl"}):
        raise ValueError("topk only applies to raw end-to-end detection heads")

    if task == "object-detection":
        if kind == "yolo-decoded":
            primary = [o for o in outputs if o.get("role") in {None, "detections"}]
            ignored = [o for o in outputs if o.get("role") == "ignored"]
            if len(primary) != 1 or len(primary) + len(ignored) != len(outputs):
                raise ValueError("Decoded YOLO requires one detections output and optional ignored auxiliary outputs")
            o = primary[0]
            axis = 1 if o.get("layout") == "BCN" else 2
            objectness = post.get("objectness", False)
            channels = len(labels) + 4 + int(objectness is True)
            if (post.get("box_format") != "xywh" or o.get("layout") not in {"BCN", "BNC"}
                    or type(objectness) is not bool
                    or len(o["shape"]) != 3 or o["shape"][0] != 1
                    or o["shape"][axis] != channels or o["shape"][3-axis] <= channels):
                raise ValueError("Decoded YOLO requires one BCN/BNC pixel-xywh output matching class count")
        elif kind == "yolo-decoded-split":
            boxes_l = [o for o in outputs if o.get("role") == "boxes"]
            scores_l = [o for o in outputs if o.get("role") == "scores"]
            if len(boxes_l) != 1 or len(scores_l) != 1 or len(outputs) != 2:
                raise ValueError("Split decoded YOLO requires one boxes and one scores output")
            bo, so = boxes_l[0], scores_l[0]
            if (post.get("box_format") != "xywh"
                    or bo.get("layout") != "BCN" or so.get("layout") != "BCN"
                    or len(bo["shape"]) != 3 or len(so["shape"]) != 3
                    or bo["shape"][0] != 1 or so["shape"][0] != 1
                    or bo["shape"][1] != 4 or so["shape"][1] != len(labels)
                    or bo["shape"][2] != so["shape"][2] or bo["shape"][2] < 1):
                raise ValueError("Split decoded YOLO requires matching BCN boxes [1,4,N] and scores [1,nc,N]")
        elif kind == "yolo-end2end":
            o = outputs[0]
            if (len(outputs) != 1 or post.get("box_format") != "xyxy"
                    or post.get("scores") != "probabilities" or o.get("layout") != "BNC"
                    or len(o["shape"]) != 3 or o["shape"][0] != 1 or o["shape"][2] != 6
                    or o.get("role") not in {None, "detections"}):
                raise ValueError("End-to-end YOLO requires BNC [1,N,6] pixel xyxy, score and class ID")
        elif kind == "yolo-distance":
            sizes = {}
            for o in outputs:
                s, role = o["shape"], o.get("role")
                channels = {"boxes": 4, "scores": len(labels)}.get(role)
                if (channels is None or o.get("layout") != "NCHW" or len(s) != 4
                        or s[0] != 1 or s[1] != channels or s[2] != s[3] or shape[1] % s[2]):
                    raise ValueError("Distance YOLO requires explicit NCHW box/class branches")
                sizes.setdefault(s[2], []).append(role)
            if any(sorted(roles) != ["boxes", "scores"] for roles in sizes.values()):
                raise ValueError("Each distance scale requires one box and one class branch")
        elif kind == "yolo-dfl":
            if post.get("reg_max") != 16 or len(labels) == 64:
                raise ValueError("DFL requires reg_max 16 and a class count other than 64")
            sizes = {}
            for o in outputs:
                s = o["shape"]
                role = o.get("role") or ("boxes" if len(s) > 1 and s[1] == 64 else "scores")
                channels = {"boxes": 64, "scores": len(labels), "score_sum": 1}.get(role)
                if (o.get("layout") != "NCHW" or len(s) != 4 or s[0] != 1 or s[1] != channels
                        or s[2] != s[3] or shape[1] % s[2]):
                    raise ValueError("Invalid DFL box/class tensor branches")
                sizes.setdefault(s[2], []).append(role)
            if any(sorted(v) not in (["boxes", "scores"], ["boxes", "score_sum", "scores"]) for v in sizes.values()):
                raise ValueError("Each DFL scale requires one box and one class branch")
        else:
            raise ValueError("Unsupported object-detection output decoder")
    elif task == "instance-segmentation":
        protos = [o for o in outputs if o.get("role") == "protos"]
        if len(protos) != 1:
            raise ValueError("Instance segmentation requires one protos output")
        proto = protos[0]
        ps = proto["shape"]
        if (proto.get("layout") != "NCHW" or len(ps) != 4 or ps[0] != 1
                or not 1 <= ps[1] <= 256 or ps[2] != ps[3] or shape[1] % ps[2]):
            raise ValueError("Invalid instance segmentation prototype tensor")
        nm = ps[1]
        if kind == "yolo-seg":
            dets = [o for o in outputs if o.get("role") == "detections"]
            if len(dets) != 1 or len(outputs) != 2:
                raise ValueError("Decoded YOLO segmentation requires detections and protos outputs")
            o = dets[0]
            axis = 1 if o.get("layout") == "BCN" else 2
            objectness = post.get("objectness", False)
            channels = len(labels) + 4 + int(objectness is True) + nm
            if (post.get("box_format") != "xywh" or o.get("layout") not in {"BCN", "BNC"}
                    or type(objectness) is not bool
                    or len(o["shape"]) != 3 or o["shape"][0] != 1
                    or o["shape"][axis] != channels or o["shape"][3-axis] < 1):
                raise ValueError("Decoded YOLO segmentation output shape does not match classes and mask channels")
        elif kind == "yolo-seg-split":
            boxes_l = [o for o in outputs if o.get("role") == "boxes"]
            scores_l = [o for o in outputs if o.get("role") == "scores"]
            coeffs_l = [o for o in outputs if o.get("role") == "mask_coeffs"]
            if len(boxes_l) != 1 or len(scores_l) != 1 or len(coeffs_l) != 1 or len(outputs) != 4:
                raise ValueError("Split YOLO segmentation requires boxes, scores, mask_coeffs and protos outputs")
            bo, so, co = boxes_l[0], scores_l[0], coeffs_l[0]
            if (post.get("box_format") != "xywh"
                    or bo.get("layout") != "BCN" or so.get("layout") != "BCN" or co.get("layout") != "BCN"
                    or len(bo["shape"]) != 3 or len(so["shape"]) != 3 or len(co["shape"]) != 3
                    or bo["shape"][0] != 1 or so["shape"][0] != 1 or co["shape"][0] != 1
                    or bo["shape"][1] != 4 or so["shape"][1] != len(labels) or co["shape"][1] != nm
                    or not (bo["shape"][2] == so["shape"][2] == co["shape"][2] >= 1)):
                raise ValueError("Split YOLO segmentation requires matching BCN boxes, scores, mask_coeffs and protos")
        elif kind == "yolo-seg-end2end":
            dets = [o for o in outputs if o.get("role") == "detections"]
            if len(dets) != 1 or len(outputs) != 2:
                raise ValueError("End-to-end YOLO segmentation requires detections and protos outputs")
            o = dets[0]
            if (post.get("box_format") != "xyxy" or post.get("scores") != "probabilities"
                    or o.get("layout") != "BNC" or len(o["shape"]) != 3
                    or o["shape"][0] != 1 or o["shape"][2] != 6 + nm):
                raise ValueError("End-to-end YOLO segmentation requires BNC [1,N,6+nm] detections")
        elif kind == "yolo-seg-dfl":
            if post.get("reg_max") != 16:
                raise ValueError("DFL segmentation requires reg_max 16")
            sizes = {}
            for o in outputs:
                if o is proto:
                    continue
                s, role = o["shape"], o.get("role")
                channels = {"boxes": 64, "scores": len(labels), "mask_coeffs": nm, "score_sum": 1}.get(role)
                if (channels is None or o.get("layout") != "NCHW" or len(s) != 4
                        or s[0] != 1 or s[1] != channels or s[2] != s[3] or shape[1] % s[2]):
                    raise ValueError("Invalid DFL segmentation tensor branches")
                sizes.setdefault(s[2], []).append(role)
            if not sizes or any(
                sorted(v) not in (["boxes", "mask_coeffs", "scores"], ["boxes", "mask_coeffs", "score_sum", "scores"])
                for v in sizes.values()
            ):
                raise ValueError("Each DFL segmentation scale requires boxes, scores and mask_coeffs branches")
        else:
            raise ValueError("Unsupported instance-segmentation output decoder")
    elif task == "classification":
        if kind != "classification":
            raise ValueError("Unsupported classification output decoder")
        multi_label = post.get("multi_label", False)
        if type(multi_label) is not bool:
            raise ValueError("multi_label must be boolean")
        if len(outputs) != 1:
            raise ValueError("Classification requires a single output tensor")
        o = outputs[0]
        if (o.get("role") not in {None, "scores", "probabilities"}
                or o["shape"] != [1, len(labels)]):
            raise ValueError("Classification output must have shape [1, num_classes]")
    elif task == "keypoint-detection":
        num_kpts = post.get("num_keypoints")
        kpt_dims = post.get("keypoint_dims", 3)
        if type(num_kpts) is not int or not 1 <= num_kpts <= 256:
            raise ValueError("num_keypoints must be an integer in 1..256")
        if kpt_dims not in {2, 3} or type(kpt_dims) is not int:
            raise ValueError("keypoint_dims must be 2 or 3")
        kpt_names = post.get("keypoint_names")
        if kpt_names is not None and (
            not isinstance(kpt_names, list) or len(kpt_names) != num_kpts
            or any(not isinstance(n, str) or not n or len(n) > 256 for n in kpt_names)
        ):
            raise ValueError("keypoint_names must match num_keypoints non-empty strings")
        if kind == "yolo-pose":
            if len(outputs) != 1:
                raise ValueError("YOLO pose requires a single output tensor")
            o = outputs[0]
            axis = 1 if o.get("layout") == "BCN" else 2
            objectness = post.get("objectness", False)
            channels = len(labels) + 4 + int(objectness is True) + num_kpts * kpt_dims
            if (post.get("box_format") != "xywh" or o.get("layout") not in {"BCN", "BNC"}
                    or type(objectness) is not bool
                    or len(o["shape"]) != 3 or o["shape"][0] != 1
                    or o["shape"][axis] != channels or o["shape"][3-axis] < 1
                    or o.get("role") not in {None, "detections"}):
                raise ValueError("Decoded YOLO pose output shape does not match classes and keypoints")
        elif kind == "yolo-pose-split":
            boxes_l = [o for o in outputs if o.get("role") == "boxes"]
            scores_l = [o for o in outputs if o.get("role") == "scores"]
            kpts_l = [o for o in outputs if o.get("role") == "keypoints"]
            if len(boxes_l) != 1 or len(scores_l) != 1 or len(kpts_l) != 1 or len(outputs) != 3:
                raise ValueError("Split YOLO pose requires boxes, scores and keypoints outputs")
            bo, so, ko = boxes_l[0], scores_l[0], kpts_l[0]
            if (post.get("box_format") != "xywh"
                    or bo.get("layout") != "BCN" or so.get("layout") != "BCN" or ko.get("layout") != "BCN"
                    or len(bo["shape"]) != 3 or len(so["shape"]) != 3 or len(ko["shape"]) != 3
                    or bo["shape"][0] != 1 or so["shape"][0] != 1 or ko["shape"][0] != 1
                    or bo["shape"][1] != 4 or so["shape"][1] != len(labels) or ko["shape"][1] != num_kpts * kpt_dims
                    or not (bo["shape"][2] == so["shape"][2] == ko["shape"][2] >= 1)):
                raise ValueError("Split YOLO pose requires matching BCN boxes, scores and keypoints")
        elif kind == "yolo-pose-end2end":
            if len(outputs) != 1:
                raise ValueError("End-to-end YOLO pose requires a single output tensor")
            o = outputs[0]
            if (post.get("box_format") != "xyxy" or post.get("scores") != "probabilities"
                    or o.get("layout") != "BNC" or len(o["shape"]) != 3
                    or o["shape"][0] != 1 or o["shape"][2] != 6 + num_kpts * kpt_dims
                    or o.get("role") not in {None, "detections"}):
                raise ValueError("End-to-end YOLO pose requires BNC [1,N,6+k*d] output")
        else:
            raise ValueError("Unsupported keypoint-detection output decoder")
    value["model_file"] = "model.rknn"
    value.pop("sha256", None)  # Always compute from the actual downloaded/uploaded artifact.
    value["memory_mb"] = 64
    return value


def bindings(app_id, verify=False):
    if not paths.valid_app_id(app_id):
        raise ValueError("Invalid application ID")
    registry = root() / app_id / "bindings.json"
    try:
        items = read_json(registry)
    except FileNotFoundError:
        return []
    if not isinstance(items, list) or len(items) > MAX_MODELS:
        raise ValueError("Invalid model bindings")
    result = []
    for item in items:
        identifier = model_id(item.get("model_id"))
        digest = item.get("sha256", "")
        if not re.fullmatch(r"[0-9a-f]{64}", digest):
            raise ValueError("Invalid model binding digest")
        directory = root() / app_id / "assets" / digest / identifier
        # No client-provided absolute paths, symlink traversal, or mutable appdata.
        current = directory
        while current != root().parent:
            info = current.lstat()
            if not stat.S_ISDIR(info.st_mode) or info.st_uid != os.getuid() or info.st_mode & 0o022:
                raise ValueError("Untrusted model asset directory")
            current = current.parent
        doc = read_json(directory / "model.json")
        checked = metadata(doc)
        if doc.get("sha256") != digest or checked["model_id"] != identifier or doc.get("model_file") != "model.rknn":
            raise ValueError("Model binding does not match its package")
        asset = directory / "model.rknn"
        fd = os.open(asset, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
        with os.fdopen(fd, "rb") as stream:
            info = os.fstat(stream.fileno())
            if not stat.S_ISREG(info.st_mode) or not 8 < info.st_size <= MAX_MODEL:
                raise ValueError("Invalid RKNN asset")
            if verify:
                sha = hashlib.sha256()
                for chunk in iter(lambda: stream.read(65536), b""):
                    sha.update(chunk)
                if sha.hexdigest() != digest:
                    raise ValueError("Registered RKNN digest mismatch")
        result.append({**item, "directory": str(directory), "path": str(asset), "size": info.st_size, "metadata": doc})
    return result
