"""Read bounded ONNX descriptors without importing an ML runtime or its weights.

Only known Ultralytics detection exports are inferred for single-file uploads.
Roboflow packages supply their own verified architecture and preprocessing.
"""
import ast
import hashlib
import json
import mmap
import os
import re
import struct

from . import workflow_model_contract as contract

# These names select an export contract, not permission to run arbitrary tensors.
# Input, output, preprocessing and converted RKNN descriptors are checked below.
SUPPORTED_ARCHITECTURES = ("yolov5", "yolov5u", "yolov7", "yolov8", "yolov9", "yolov10", "yolov11", "yolov12", "yolo26")


def normalize_architecture(value):
    value = str(value or "").lower()
    if value.endswith(("-seg", "_seg", "-pose", "_pose", "-cls", "_cls")):
        base = re.sub(r"[-_](?:seg|pose|cls)$", "", value)
        mapped = {"yolo5": "yolov5", "yolo5u": "yolov5u", "yolo7": "yolov7", "yolo8": "yolov8",
                  "yolo9": "yolov9", "yolo10": "yolov10", "yolo11": "yolov11",
                  "yolo12": "yolov12", "yolo26": "yolov26", "yolov26": "yolo26"}.get(base, base)
        if mapped in SUPPORTED_ARCHITECTURES:
            return mapped
    return {"yolo5": "yolov5", "yolo5u": "yolov5u", "yolo7": "yolov7", "yolo8": "yolov8",
            "yolo9": "yolov9", "yolo10": "yolov10", "yolo11": "yolov11",
            "yolo12": "yolov12", "yolov26": "yolo26"}.get(value, value)


class ModelFormatError(ValueError):
    pass


def _varint(data, offset, end):
    value = 0
    for shift in range(0, 70, 7):
        if offset >= end:
            break
        byte = data[offset]
        offset += 1
        value |= (byte & 127) << shift
        if byte < 128:
            return value, offset
    raise ModelFormatError("unsupported_onnx")


def _fields(data, start=0, end=None):
    end = len(data) if end is None else end
    offset = start
    while offset < end:
        tag, offset = _varint(data, offset, end)
        number, wire = tag >> 3, tag & 7
        if not number:
            raise ModelFormatError("unsupported_onnx")
        if wire == 2:
            size, offset = _varint(data, offset, end)
            stop = offset + size
        elif wire in (1, 5):
            stop = offset + (8 if wire == 1 else 4)
        elif wire == 0:
            _, stop = _varint(data, offset, end)
        else:
            raise ModelFormatError("unsupported_onnx")
        if stop > end:
            raise ModelFormatError("unsupported_onnx")
        yield number, wire, offset, stop
        offset = stop


def _text(data, start, end):
    if end - start > 65536:
        raise ModelFormatError("unsupported_onnx")
    return data[start:end].decode("utf-8")


def _tensor(data, start, end):
    name, dtype, shape = "", None, []
    for number, wire, a, b in _fields(data, start, end):
        if number == 1 and wire == 2:
            name = _text(data, a, b)
        if number != 2 or wire != 2:
            continue
        for field, kind, c, d in _fields(data, a, b):
            if field != 1 or kind != 2:
                continue
            for sub, subwire, e, f in _fields(data, c, d):
                if sub == 1 and subwire == 0:
                    dtype, _ = _varint(data, e, f)
                elif sub == 2 and subwire == 2:
                    for dim, dimwire, g, h in _fields(data, e, f):
                        if dim != 1 or dimwire != 2:
                            continue
                        size = None
                        for key, keywire, i, j in _fields(data, g, h):
                            if key == 1 and keywire == 0:
                                size, _ = _varint(data, i, j)
                        if not size or len(shape) >= 8:
                            raise ModelFormatError("dynamic_onnx_unsupported")
                        shape.append(size)
    if not name or dtype != 1 or not shape:
        raise ModelFormatError("unsupported_onnx")
    return {"name": name, "shape": shape, "dtype": "float32"}


def describe(path):
    inputs, outputs, properties = [], [], {}
    if not 0 < path.stat().st_size <= contract.MAX_MODEL:
        raise ModelFormatError("model_too_large")
    try:
        with path.open("rb") as stream, mmap.mmap(stream.fileno(), 0, access=mmap.ACCESS_READ) as data:
            for number, wire, start, end in _fields(data):
                if number == 7 and wire == 2:
                    for field, kind, a, b in _fields(data, start, end):
                        if field in (11, 12) and kind == 2:
                            target = inputs if field == 11 else outputs
                            if len(target) >= 12:
                                raise ModelFormatError("unsupported_onnx")
                            target.append(_tensor(data, a, b))
                elif number == 14 and wire == 2:
                    item = {field: _text(data, a, b) for field, kind, a, b in _fields(data, start, end)
                            if field in (1, 2) and kind == 2}
                    if 1 in item and 2 in item:
                        if len(properties) >= 64:
                            raise ModelFormatError("unsupported_onnx")
                        properties[item[1]] = item[2]
    except (UnicodeError, IndexError, OverflowError) as exc:
        raise ModelFormatError("unsupported_onnx") from exc
    return inputs, outputs, properties


def _extract_keypoint_names(meta_kpts):
    if isinstance(meta_kpts, list):
        entries = meta_kpts
    elif isinstance(meta_kpts, dict):
        entries = list(meta_kpts.values())
    else:
        return None
    for entry in entries:
        if isinstance(entry, dict) and isinstance(entry.get("keypoints"), dict):
            mapping = entry["keypoints"]
            names = [mapping[str(i)] for i in range(len(mapping)) if str(i) in mapping]
            if not names:
                names = [mapping[i] for i in range(len(mapping)) if i in mapping]
            if names:
                return names
    return None


def metadata(path, model_id, *, architecture=None, labels=None, configuration=None, task=None, keypoints_metadata=None):
    inputs, outputs, properties = describe(path)
    if architecture is None:
        description = properties.get("description", "").lower()
        match = re.search(r"\byolo(v?(?:5|7|8|9|10|11|12|26))(?:[nslmx])?(u)?\b", description)
        ultralytics_task = {
            "detect": "object-detection",
            "segment": "instance-segmentation",
            "classify": "classification",
            "pose": "keypoint-detection",
        }.get(properties.get("task"))
        if (properties.get("author") != "Ultralytics" or ultralytics_task is None
                or not match):
            raise ModelFormatError("unsupported_onnx")
        task = task or ultralytics_task
        architecture = normalize_architecture("yolo" + match[1] + (match[2] or ""))
        try:
            names = ast.literal_eval(properties.get("names", ""))
            labels = [names[i] for i in range(len(names))] if isinstance(names, dict) else names
        except (ValueError, SyntaxError, KeyError, TypeError, RecursionError) as exc:
            raise ModelFormatError("model_labels_missing") from exc
    task = task or "object-detection"
    if task not in contract.SUPPORTED_TASKS:
        raise ModelFormatError("unsupported_model_task")
    architecture = normalize_architecture(architecture)
    if task != "classification" and architecture not in SUPPORTED_ARCHITECTURES:
        raise ModelFormatError("unsupported_model_architecture")
    if len(inputs) != 1 or not outputs or not isinstance(labels, list) or not labels:
        raise ModelFormatError("unsupported_onnx")
    shape = inputs[0]["shape"]
    if (len(shape) != 4 or shape[:2] != [1, 3] or shape[2] != shape[3]
            or shape[2] > 1280 or (task != "classification" and shape[2] % 32)):
        raise ModelFormatError("unsupported_onnx")
    size = shape[2]
    post_config = (configuration or {}).get("post_processing") or {}
    if not isinstance(post_config, dict):
        raise ModelFormatError("unsupported_model_preprocessing")
    args = {}
    try:
        args = ast.literal_eval(properties.get("args", "{}"))
    except (ValueError, SyntaxError, RecursionError):
        pass
    fused = post_config.get("fused") is True or (isinstance(args, dict) and args.get("nms") is True)
    resize_mode = "center-crop" if (configuration is None and task == "classification") else "letterbox"
    padding = 114 if resize_mode == "letterbox" else None
    if configuration is not None:
        if not isinstance(configuration, dict):
            raise ModelFormatError("unsupported_model_preprocessing")
        network = configuration.get("network_input") or {}
        preprocessing = configuration.get("image_pre_processing") or {}
        if not isinstance(network, dict) or not isinstance(preprocessing, dict):
            raise ModelFormatError("unsupported_model_preprocessing")
        allowed_resize = {"letterbox", "stretch", "center-crop"}
        resize_mode = network.get("resize_mode")
        if (any(key != "auto-orient" and value.get("enabled", True)
                for key, value in preprocessing.items() if isinstance(value, dict))
                or network.get("training_input_size") != {"height": size, "width": size}
                or network.get("color_mode") != "rgb" or resize_mode not in allowed_resize
                or network.get("input_channels") != 3 or network.get("scaling_factor") != 255
                or network.get("normalization") is not None):
            raise ModelFormatError("unsupported_model_preprocessing")
        if task != "classification" and (post_config.get("type") != "nms" or type(post_config.get("fused")) is not bool):
            raise ModelFormatError("unsupported_model_preprocessing")
        padding = network.get("padding_value", 0) if resize_mode == "letterbox" else None

    objectness = architecture in {"yolov5", "yolov7"}
    candidates = [sum((size // stride) ** 2 for stride in strides) * (3 if objectness else 1)
                  for strides in ((8, 16, 32), (8, 16, 32, 64))]

    if task == "object-detection":
        channels = len(labels) + (5 if objectness else 4)
        if len(outputs) == 1:
            output = outputs[0]
            out_shape = output["shape"]
            # YOLO10/26 use xyxy, confidence, class ID in their end-to-end export.
            # Some Roboflow packages still declare post_processing.fused=false, so
            # require the known architecture as well as the actual BNC output layout.
            if (len(out_shape) == 3 and out_shape[0] == 1 and out_shape[2] == 6
                    and (architecture in {"yolov10", "yolo26"} or fused)):
                layout = "BNC"
                post = {"kind": "yolo-end2end", "scores": "probabilities", "box_format": "xyxy"}
            else:
                if len(out_shape) != 3 or out_shape[0] != 1 or fused:
                    raise ModelFormatError("unsupported_model_output")
                if out_shape[1] == channels and out_shape[2] in candidates:
                    layout = "BCN"
                elif out_shape[2] == channels and out_shape[1] in candidates:
                    layout = "BNC"
                else:
                    raise ModelFormatError("unsupported_model_output")
                post = {"kind": "yolo-decoded", "scores": "probabilities", "box_format": "xywh"}
                if objectness:
                    post["objectness"] = True
            out_specs = [{**output, "layout": layout, "role": "detections"}]
        elif objectness and len(outputs) in {4, 5} and not fused:
            # Legacy YOLOv5/v7 exports include the decoded 3D tensor plus 3-4
            # un-concatenated 5D anchor branches [1, 3, grid, grid, 5+nc].
            primary_list = [o for o in outputs if len(o["shape"]) == 3]
            aux_list = [o for o in outputs if len(o["shape"]) == 5]
            if len(primary_list) != 1 or len(aux_list) != len(outputs) - 1:
                raise ModelFormatError("unsupported_onnx")
            primary = primary_list[0]
            ps = primary["shape"]
            if ps[0] != 1:
                raise ModelFormatError("unsupported_model_output")
            if ps[1] == channels and ps[2] in candidates:
                layout, total = "BCN", ps[2]
            elif ps[2] == channels and ps[1] in candidates:
                layout, total = "BNC", ps[1]
            else:
                raise ModelFormatError("unsupported_model_output")
            aux_total = 0
            for aux in aux_list:
                s = aux["shape"]
                if s[0] != 1 or s[1] != 3 or s[2] != s[3] or s[4] != channels or size % s[2]:
                    raise ModelFormatError("unsupported_model_output")
                aux_total += 3 * s[2] * s[3]
            if aux_total != total:
                raise ModelFormatError("unsupported_model_output")
            post = {"kind": "yolo-decoded", "scores": "probabilities", "box_format": "xywh", "objectness": True}
            out_specs = [
                {**o, "layout": layout, "role": "detections"} if o is primary
                else {**o, "layout": "NDHWC", "role": "ignored"}
                for o in outputs
            ]
        else:
            raise ModelFormatError("unsupported_onnx")
    elif task == "instance-segmentation":
        if len(outputs) != 2:
            raise ModelFormatError("unsupported_onnx")
        protos_list = [o for o in outputs if len(o["shape"]) == 4]
        dets_list = [o for o in outputs if len(o["shape"]) == 3]
        if len(protos_list) != 1 or len(dets_list) != 1:
            raise ModelFormatError("unsupported_model_output")
        proto, det = protos_list[0], dets_list[0]
        ps, ds = proto["shape"], det["shape"]
        if ps[0] != 1 or not 1 <= ps[1] <= 256 or ps[2] != ps[3] or size % ps[2]:
            raise ModelFormatError("unsupported_model_output")
        nm = ps[1]
        channels = len(labels) + (5 if objectness else 4) + nm
        if ds[0] == 1 and ds[2] == 6 + nm and (architecture in {"yolov10", "yolo26"} or fused):
            layout = "BNC"
            post = {"kind": "yolo-seg-end2end", "scores": "probabilities", "box_format": "xyxy"}
        else:
            if ds[0] != 1 or fused:
                raise ModelFormatError("unsupported_model_output")
            if ds[1] == channels and ds[2] in candidates:
                layout = "BCN"
            elif ds[2] == channels and ds[1] in candidates:
                layout = "BNC"
            else:
                raise ModelFormatError("unsupported_model_output")
            post = {"kind": "yolo-seg", "scores": "probabilities", "box_format": "xywh"}
            if objectness:
                post["objectness"] = True
        out_specs = [
            {**o, "layout": layout, "role": "detections"} if o is det
            else {**o, "layout": "NCHW", "role": "protos"}
            for o in outputs
        ]
    elif task == "classification":
        if len(outputs) != 1 or outputs[0]["shape"] != [1, len(labels)]:
            raise ModelFormatError("unsupported_model_output")
        post_type = str(post_config.get("type", "")).lower()
        multi_label = bool((configuration or {}).get("multi_label", False) or post_type == "sigmoid")
        scores = "logits" if post_type in {"softmax", "sigmoid"} else "probabilities"
        post = {"kind": "classification", "scores": scores, "multi_label": multi_label}
        out_specs = [{**outputs[0], "layout": "NC", "role": "scores"}]
    elif task == "keypoint-detection":
        if len(outputs) != 1 or len(outputs[0]["shape"]) != 3 or outputs[0]["shape"][0] != 1:
            raise ModelFormatError("unsupported_model_output")
        output = outputs[0]
        ds = output["shape"]
        num_kpts, kpt_dims, kpt_names = None, 3, None
        if "kpt_shape" in properties:
            try:
                parsed = ast.literal_eval(properties["kpt_shape"])
                if isinstance(parsed, (list, tuple)) and len(parsed) == 2:
                    num_kpts, kpt_dims = int(parsed[0]), int(parsed[1])
            except (ValueError, SyntaxError, TypeError):
                raise ModelFormatError("unsupported_model_output") from None
        if keypoints_metadata is not None:
            names = _extract_keypoint_names(keypoints_metadata)
            if names:
                kpt_names = names
                num_kpts = num_kpts or len(names)
        if configuration is not None:
            meta_kpts = configuration.get("keypoints_metadata") or configuration.get("skeleton")
            names = _extract_keypoint_names(meta_kpts)
            if names:
                kpt_names = kpt_names or names
                num_kpts = num_kpts or len(names)
            if isinstance(configuration.get("num_keypoints"), int):
                num_kpts = configuration["num_keypoints"]
        base_channels = len(labels) + (5 if objectness else 4)
        end2end_candidate = (architecture in {"yolov10", "yolo26"} or fused)
        if end2end_candidate and ds[2] > 6:
            rem = ds[2] - 6
            if num_kpts is None and rem % kpt_dims == 0:
                num_kpts = rem // kpt_dims
            if num_kpts is None or rem != num_kpts * kpt_dims:
                raise ModelFormatError("unsupported_model_output")
            layout = "BNC"
            post = {"kind": "yolo-pose-end2end", "scores": "probabilities", "box_format": "xyxy",
                    "num_keypoints": num_kpts, "keypoint_dims": kpt_dims}
        else:
            if fused:
                raise ModelFormatError("unsupported_model_output")
            layout = None
            for cand_layout, c_axis, n_axis in (("BCN", 1, 2), ("BNC", 2, 1)):
                if ds[n_axis] in candidates and ds[c_axis] > base_channels:
                    rem = ds[c_axis] - base_channels
                    if num_kpts is None and rem % kpt_dims == 0:
                        num_kpts = rem // kpt_dims
                    if num_kpts is not None and rem == num_kpts * kpt_dims:
                        layout = cand_layout
                        break
            if layout is None:
                raise ModelFormatError("unsupported_model_output")
            post = {"kind": "yolo-pose", "scores": "probabilities", "box_format": "xywh",
                    "num_keypoints": num_kpts, "keypoint_dims": kpt_dims}
            if objectness:
                post["objectness"] = True
        if kpt_names and len(kpt_names) == num_kpts:
            post["keypoint_names"] = kpt_names
        out_specs = [{**output, "layout": layout, "role": "detections"}]
    else:
        raise ModelFormatError("unsupported_model_task")

    input_spec = {
        "name": inputs[0]["name"], "shape": [1, size, size, 3], "dtype": "uint8",
        "layout": "NHWC", "color_format": "RGB", "normalization": "baked",
        "resize_mode": resize_mode,
    }
    if padding is not None:
        input_spec["padding_value"] = padding

    return contract.metadata({
        "schema_version": 1, "model_id": model_id, "platform": "rv1126b", "format": "rknn",
        "task": task, "labels": labels,
        "source_architecture": architecture,
        "input": input_spec,
        "outputs": out_specs,
        "postprocess": post,
    })


def _encode_varint(value):
    if value < 0:
        value &= (1 << 64) - 1
    out = bytearray()
    while value > 127:
        out.append((value & 127) | 128)
        value >>= 7
    out.append(value)
    return bytes(out)


def _encode_field(number, value):
    if isinstance(value, int):
        return _encode_varint(number << 3) + _encode_varint(value)
    if isinstance(value, str):
        value = value.encode("utf-8")
    return _encode_varint((number << 3) | 2) + _encode_varint(len(value)) + value


def _encode_value_info(name, shape):
    dims = b"".join(_encode_field(1, _encode_field(1, int(size))) for size in shape)
    tensor_type = _encode_field(1, 1) + _encode_field(2, dims)
    return _encode_field(1, name) + _encode_field(2, _encode_field(1, tensor_type))


def _parse_node(data, start, end):
    inputs, outputs, op_type, axis = [], [], "", None
    for number, wire, a, b in _fields(data, start, end):
        if number == 1 and wire == 2:
            inputs.append(_text(data, a, b))
        elif number == 2 and wire == 2:
            outputs.append(_text(data, a, b))
        elif number == 4 and wire == 2:
            op_type = _text(data, a, b)
        elif number == 5 and wire == 2:
            attr_name, attr_i = "", None
            for an, aw, aa, ab in _fields(data, a, b):
                if an == 1 and aw == 2:
                    attr_name = _text(data, aa, ab)
                elif an == 3 and aw == 0:
                    attr_i, _ = _varint(data, aa, ab)
            if attr_name == "axis" and attr_i is not None:
                axis = attr_i - (1 << 64) if attr_i >= (1 << 63) else attr_i
    return op_type, inputs, outputs, axis


def split_concat_output(path, doc):
    """Split a final BCN Concat(boxes, sigmoid_scores, ...) before INT8 RKNN conversion.

    RKNN INT8 quantizes a concatenated [boxes(0..640), scores(0..1), ...] tensor
    with a single scale (~2.76), rounding all probabilities in [0, 1] to 0.0.
    Removing only that final Concat node preserves separate per-tensor scales.
    Returns (updated_doc, updated_source_info) or (doc, None) if unchanged.
    """
    post = doc.get("postprocess") or {}
    kind = post.get("kind")
    if kind not in {"yolo-decoded", "yolo-seg", "yolo-pose"} or post.get("objectness"):
        return doc, None
    det = next((o for o in doc["outputs"] if o.get("role") in {None, "detections"}), None)
    if not det or det.get("layout") != "BCN":
        return doc, None
    det_name = det["name"]
    nc = len(doc["labels"])
    n_anchors = det["shape"][2]
    if kind == "yolo-decoded":
        expected_inputs = 2
        extra_role, extra_ch = None, 0
        new_kind = "yolo-decoded-split"
    elif kind == "yolo-seg":
        expected_inputs = 3
        proto = next(o for o in doc["outputs"] if o.get("role") == "protos")
        extra_role, extra_ch = "mask_coeffs", proto["shape"][1]
        new_kind = "yolo-seg-split"
    else:
        expected_inputs = 3
        extra_role = "keypoints"
        extra_ch = post["num_keypoints"] * post.get("keypoint_dims", 3)
        new_kind = "yolo-pose-split"

    raw = path.read_bytes()
    graph_span = None
    for number, wire, start, end in _fields(raw):
        if number == 7 and wire == 2:
            graph_span = (start, end)
            break
    if graph_span is None:
        return doc, None

    g_start, g_end = graph_span
    producers = {}
    consumers = set()
    target_node_span = None
    target_inputs = None

    pos = g_start
    while pos < g_end:
        entry_start = pos
        tag, next_pos = _varint(raw, pos, g_end)
        number, wire = tag >> 3, tag & 7
        if wire == 2:
            size, body_start = _varint(raw, next_pos, g_end)
            body_end = body_start + size
        elif wire in (1, 5):
            body_start = next_pos
            body_end = next_pos + (8 if wire == 1 else 4)
        elif wire == 0:
            body_start = next_pos
            _, body_end = _varint(raw, next_pos, g_end)
        else:
            return doc, None
        if number == 1 and wire == 2:
            op_type, n_in, n_out, axis = _parse_node(raw, body_start, body_end)
            for out_name in n_out:
                producers[out_name] = op_type
            consumers.update(n_in)
            if det_name in n_out and op_type == "Concat" and axis in (1, -2) and len(n_in) == expected_inputs and len(n_out) == 1:
                target_node_span = (entry_start, body_end)
                target_inputs = n_in
        pos = body_end

    if target_node_span is None or det_name in consumers:
        return doc, None
    # Require unambiguous Ultralytics [boxes, Sigmoid(scores), (extra)] tail.
    if producers.get(target_inputs[1]) != "Sigmoid":
        return doc, None
    if len(set(target_inputs)) != expected_inputs:
        return doc, None

    replacement_specs = [
        {"name": target_inputs[0], "shape": [1, 4, n_anchors], "dtype": "float32", "layout": "BCN", "role": "boxes"},
        {"name": target_inputs[1], "shape": [1, nc, n_anchors], "dtype": "float32", "layout": "BCN", "role": "scores"},
    ]
    if extra_role is not None:
        replacement_specs.append(
            {"name": target_inputs[2], "shape": [1, extra_ch, n_anchors], "dtype": "float32", "layout": "BCN", "role": extra_role}
        )
    replacement_bytes = b"".join(_encode_field(12, _encode_value_info(s["name"], s["shape"])) for s in replacement_specs)

    new_graph = bytearray()
    pos = g_start
    replaced_output = False
    while pos < g_end:
        entry_start = pos
        tag, next_pos = _varint(raw, pos, g_end)
        number, wire = tag >> 3, tag & 7
        if wire == 2:
            size, body_start = _varint(raw, next_pos, g_end)
            body_end = body_start + size
        elif wire in (1, 5):
            body_start = next_pos
            body_end = next_pos + (8 if wire == 1 else 4)
        elif wire == 0:
            body_start = next_pos
            _, body_end = _varint(raw, next_pos, g_end)
        else:
            return doc, None
        if (entry_start, body_end) == target_node_span:
            pass
        elif number == 12 and wire == 2 and _tensor(raw, body_start, body_end)["name"] == det_name:
            new_graph.extend(replacement_bytes)
            replaced_output = True
        else:
            new_graph.extend(raw[entry_start:body_end])
        pos = body_end

    if not replaced_output:
        return doc, None

    new_model = bytearray()
    pos = 0
    while pos < len(raw):
        entry_start = pos
        tag, next_pos = _varint(raw, pos, len(raw))
        number, wire = tag >> 3, tag & 7
        if wire == 2:
            size, body_start = _varint(raw, next_pos, len(raw))
            body_end = body_start + size
        elif wire in (1, 5):
            body_start = next_pos
            body_end = next_pos + (8 if wire == 1 else 4)
        elif wire == 0:
            body_start = next_pos
            _, body_end = _varint(raw, next_pos, len(raw))
        else:
            return doc, None
        if number == 7 and wire == 2 and (body_start, body_end) == graph_span:
            new_model.extend(_encode_field(7, bytes(new_graph)))
        else:
            new_model.extend(raw[entry_start:body_end])
        pos = body_end

    new_outputs = []
    for o in doc["outputs"]:
        if o["name"] == det_name:
            new_outputs.extend(replacement_specs)
        else:
            new_outputs.append(o)
    updated_doc = contract.metadata({
        **doc,
        "outputs": new_outputs,
        "postprocess": {**post, "kind": new_kind},
    })
    tmp = path.with_suffix(".split.part")
    try:
        with tmp.open("wb") as handle:
            handle.write(new_model)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(tmp, path)
    finally:
        tmp.unlink(missing_ok=True)
    return updated_doc, {"size": len(new_model), "sha256": hashlib.sha256(new_model).hexdigest()}


def converted_metadata(path, prepared):
    """SenseCraft may cut YOLO's decoder off during conversion.

    RKNN v6 carries length-prefixed compiler attributes in its header. Read only
    this bounded descriptive record, then require a known YOLO output contract.
    A real broker-authorized inference still verifies the generated contract.
    """
    with path.open("rb") as stream:
        header = stream.read(256 * 1024)
    if header[:8] != b"RKNN\x00\x00\x00\x00" or len(header) < 24 or struct.unpack_from("<Q", header, 8)[0] != 6:
        raise ModelFormatError("unsupported_rknn_metadata")
    start = header.find(b"{'attrs': {")
    if start < 4:
        raise ModelFormatError("unsupported_rknn_metadata")
    length = struct.unpack_from("<I", header, start-4)[0]
    if not 0 < length <= 128 * 1024 or start + length >= len(header) or header[start+length] != 0:
        raise ModelFormatError("unsupported_rknn_metadata")
    try:
        attrs = ast.literal_eval(header[start:start+length].decode())["attrs"]
        inputs = [(name, value) for name, value in attrs.items() if value.get("is_output") is False]
        outputs = sorted(((name, value) for name, value in attrs.items() if value.get("is_output") is True), key=lambda item: item[1]["idx"])
        size = prepared["input"]["shape"][1]
        if len(inputs) != 1:
            raise ValueError()
        name, inp = inputs[0]
        if (name != prepared["input"]["name"] or inp.get("shape") != [1, 3, size, size]
                or inp.get("mean") != [0, 0, 0] or inp.get("std") != [255, 255, 255]
                or inp.get("rgb2bgr") is not False):
            raise ValueError()
        prep_outputs = prepared["outputs"]
        if len(outputs) == len(prep_outputs):
            prep_by_name = {prep["name"]: prep for prep in prep_outputs}
            if (len(prep_by_name) == len(prep_outputs)
                    and all(out_name in prep_by_name
                            and out.get("shape") == prep_by_name[out_name]["shape"]
                            and out.get("dtype") == "float32"
                            for out_name, out in outputs)):
                return contract.metadata({
                    **prepared,
                    "outputs": [{**prep_by_name[out_name], "name": out_name} for out_name, _ in outputs],
                })
            if all(out.get("shape") == prep["shape"] and out.get("dtype") == "float32"
                   for (_, out), prep in zip(outputs, prep_outputs)):
                return contract.metadata({
                    **prepared,
                    "outputs": [{**prep, "name": out_name} for (out_name, _), prep in zip(outputs, prep_outputs)],
                })
        if (prepared.get("task") == "object-detection"
                and prepared.get("postprocess", {}).get("kind") == "yolo-decoded"
                and len(outputs) == 1):
            primary = next((o for o in prep_outputs if o.get("role") in {None, "detections"}), None)
            if primary and outputs[0][1].get("shape") == primary["shape"] and outputs[0][1].get("dtype") == "float32":
                return contract.metadata({**prepared, "outputs": [{**primary, "name": outputs[0][0]}]})
        if (prepared.get("task") == "instance-segmentation"
                and len(outputs) == 10 and [out["idx"] for _, out in outputs] == list(range(10))):
            if prepared.get("postprocess", {}).get("objectness"):
                raise ValueError()
            prep_proto = next((o for o in prep_outputs if o.get("role") == "protos"), None)
            if not prep_proto:
                raise ValueError()
            nm = prep_proto["shape"][1]
            tensors, proto_found = [], False
            for out_name, value in outputs:
                if value.get("dtype") != "float32" or value.get("layout") != "nchw":
                    raise ValueError()
                if not proto_found and value.get("shape") == prep_proto["shape"]:
                    tensors.append({"name": out_name, "shape": value["shape"], "dtype": "float32", "layout": "NCHW", "role": "protos"})
                    proto_found = True
                    continue
                match = re.fullmatch(r"/model\.\d+/cv([234])\.([012])/.*/Conv_output_0", out_name)
                if not match:
                    raise ValueError()
                role = {"2": "boxes", "3": "scores", "4": "mask_coeffs"}[match[1]]
                grid = size // (8 * 2 ** int(match[2]))
                expected_c = {"boxes": 64, "scores": len(prepared["labels"]), "mask_coeffs": nm}[role]
                if value.get("shape") != [1, expected_c, grid, grid]:
                    raise ValueError()
                tensors.append({"name": out_name, "shape": value["shape"], "dtype": "float32", "layout": "NCHW", "role": role})
            if not proto_found:
                raise ValueError()
            post = {"kind": "yolo-seg-dfl", "scores": "logits", "reg_max": 16}
            return contract.metadata({**prepared, "outputs": tensors, "postprocess": post})
        if prepared.get("task", "object-detection") != "object-detection":
            raise ValueError()
        if len(outputs) not in {6, 9} or [out["idx"] for _, out in outputs] != list(range(len(outputs))):
            raise ValueError()
        tensors, heads = [], set()
        # A converter may expose the detection head before its decoder. YOLO26
        # regresses distances directly; other supported raw heads use DFL.
        distance = prepared.get("source_architecture") == "yolo26"
        if prepared.get("postprocess", {}).get("objectness"):
            raise ValueError()  # Anchor-based raw heads need their actual anchors.
        for name, value in outputs:
            if value.get("dtype") != "float32" or value.get("layout") != "nchw":
                raise ValueError()
            s = value.get("shape")
            if (len(outputs) == 9 and not distance and isinstance(s, list) and len(s) == 4
                    and s[0] == 1 and s[1] == 1 and s[2] == s[3] and size % s[2] == 0
                    and (size // s[2]) in {8, 16, 32}):
                tensors.append({"name": name, "shape": s, "dtype": "float32", "layout": "NCHW", "role": "score_sum"})
                continue
            match = re.fullmatch(r"/model\.\d+/(?:(one2one|one2many)_)?cv([23])\.([012])/.*/Conv_output_0", name)
            if not match:
                raise ValueError()
            heads.add(match[1])
            role = "boxes" if match[2] == "2" else "scores"
            grid = size // (8 * 2 ** int(match[3]))
            if s != [1, (4 if distance else 64) if role == "boxes" else len(prepared["labels"]), grid, grid]:
                raise ValueError()
            tensors.append({"name": name, "shape": s, "dtype": "float32", "layout": "NCHW", "role": role})
        if len(heads) != 1:
            raise ValueError()
        post = {"kind": "yolo-distance", "scores": "logits"} if distance else {
            "kind": "yolo-dfl", "scores": "logits", "reg_max": 16}
        end2end = prepared["postprocess"]["kind"] == "yolo-end2end"
        if end2end and prepared.get("source_architecture") not in {"yolov10", "yolo26"}:
            # A cut fused-NMS graph is not a native one2one TopK graph. Its
            # embedded IoU threshold/selection limits must not be guessed.
            raise ValueError()
        if "one2many" in heads and end2end:
            raise ValueError()  # Conversion changed the source detection branch.
        if "one2one" in heads or (heads == {None} and end2end):
            if not end2end:
                raise ValueError()  # No source selection limit to reproduce.
            post.update(nms=False, topk=prepared["outputs"][0]["shape"][1])
        elif distance:
            post["nms"] = True
        return contract.metadata({**prepared, "outputs": tensors, "postprocess": post})
    except (ValueError, TypeError, KeyError, AttributeError, SyntaxError, RecursionError, UnicodeError) as exc:
        raise ModelFormatError("unsupported_rknn_metadata") from exc
