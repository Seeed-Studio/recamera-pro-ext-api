"""Typed, scheduled model factory for CLIP dual-tower search.

Mirrors open-vocabulary/model_contracts.py: AppMgr owns NPU authorization and
native handles; the app talks to the inference scheduler over its unix socket
with strict tensor contracts (image tower uint8 NHWC, text tower float32 ids).
"""
import os

from kit.errors import CapabilityError, InferenceError
from kit.runtime.engine import ModelSpec, TensorSpec
from kit.runtime.remote import RemoteRknnSession, configured_inference_socket


def model_spec(path):
    filename = os.path.basename(path)
    if filename.startswith("clip_images"):
        return ModelSpec(path=path, name="image_encoder", inputs=(
            TensorSpec("pixel_values", (1, 224, 224, 3), "uint8", "NHWC"),
        ))
    if filename.startswith("clip_v21") or filename.startswith("clip_text"):
        # Same contract as the proven open-vocabulary app: float32 ids, native
        # graph uses integer indices and RKNNLite converts. The manifest models
        # entry deliberately omits "input" so the scheduler keeps the ctypes
        # fall-back-to-RKNNLite path (may_fall_back=True) for this int64 graph.
        return ModelSpec(path=path, name="text_encoder", inputs=(
            TensorSpec("input_ids", (1, 20), "float32", "NC"),
        ))
    raise ValueError(f"unexpected clip-search model: {filename}")


def load_scheduled_model(path):
    socket_path = configured_inference_socket()
    if not socket_path:
        raise CapabilityError(
            "CLIP search requires the AppMgr inference scheduling endpoint; "
            "start the app from App Center",
            operation="clip_search.model.load",
            code="scheduled_service_required",
        )
    try:
        return RemoteRknnSession(model_spec(path), socket_path=socket_path,
                                 strict_inputs=True, shared_io=False)
    except InferenceError as exc:
        if "CtypesUnsupportedModel" not in str(exc):
            raise
        raise CapabilityError(
            "Inference service could not select RKNNLite for the CLIP model. "
            "Check the service version and ESK_RKNN_BACKEND (auto or rknnlite). "
            f"Raw error: {exc}",
            operation="clip_search.model.load",
            code="clip_search_backend_unsupported",
        ) from exc
