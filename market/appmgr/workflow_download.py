"""Read Roboflow definitions and publish the managed snapshot before startup."""
import ast
import errno
import hashlib
import http.client
import json
import math
import os
import re
import ssl
import stat
from contextlib import closing, contextmanager
from pathlib import Path
from secrets import token_hex
from urllib.parse import urlencode, urlsplit

from . import paths


_BLOCK_ID_RE = re.compile(r"[A-Za-z0-9_./@-]{1,80}")
_GPU_VLM_HINTS = (
    "glm_ocr", "lmm", "vlm", "sam", "segment_anything", "clip", "florence",
    "paligemma", "qwen", "moondream", "smolvlm", "cogvlm", "easy_ocr",
    "doctr", "trocr", "pp_ocr", "google_vision_ocr", "ocr_model", "ocr@",
    "yolo_world", "grounding_dino", "owlv2", "open_ai", "openai", "anthropic",
    "claude", "google_gemini", "gemini", "depth_estimation", "rfdetr",
    "semantic_segmentation", "action_recognition",
)


def installed_supported_blocks(app_id):
    """Read supported block identifiers from the installed venv without importing it."""
    if not isinstance(app_id, str) or not paths.valid_app_id(app_id):
        return None, {}
    base = Path(paths.venv_dir(app_id)) / "current"
    if not base.is_dir():
        return None, {}
    catalog_path = None
    for candidate in sorted(base.glob("lib/python*/site-packages/inference/core/workflows/core_steps/catalog_rv1126b.py")):
        if candidate.is_file() and candidate.stat().st_size <= 512 * 1024:
            catalog_path = candidate
            break
    if catalog_path is None:
        return None, {}
    try:
        tree = ast.parse(catalog_path.read_text(encoding="utf-8"))
    except (OSError, UnicodeError, SyntaxError):
        return None, {}
    supported, unavailable = None, {}
    for node in tree.body:
        if not isinstance(node, ast.Assign) or len(node.targets) != 1 or not isinstance(node.targets[0], ast.Name):
            continue
        name = node.targets[0].id
        if name == "BLOCK_TYPE_TO_MODULE":
            try:
                value = ast.literal_eval(node.value)
                if isinstance(value, dict) and value:
                    supported = frozenset(str(k) for k in value)
            except (ValueError, TypeError):
                pass
        elif name == "UNAVAILABLE_DEPENDENCIES":
            try:
                value = ast.literal_eval(node.value)
                if isinstance(value, dict):
                    unavailable = {str(k).lower(): str(v) for k, v in value.items()}
            except (ValueError, TypeError):
                pass
    return supported, unavailable


def classify_unsupported_block(block_type, unavailable=None):
    lower = str(block_type or "").lower()
    for key in (unavailable or ()):
        short = key.split("/", 1)[-1]
        if key in lower or (short and short in lower):
            return "missing_dep"
    if any(hint in lower for hint in _GPU_VLM_HINTS):
        return "gpu_vlm"
    return "unsupported_block"


def _collect_step_types(spec, found):
    if not isinstance(spec, dict):
        return
    for step in spec.get("steps", []) or []:
        if not isinstance(step, dict):
            continue
        step_type = step.get("type")
        if isinstance(step_type, str) and step_type.strip():
            found.append(step_type.strip())
        nested = step.get("workflow_definition")
        if isinstance(nested, dict):
            _collect_step_types(nested, found)


def validate_supported_blocks(spec, app_id):
    supported, unavailable = installed_supported_blocks(app_id)
    if not supported:
        return
    step_types = []
    _collect_step_types(spec, step_types)
    unsupported = []
    for block_type in step_types:
        if block_type not in supported and block_type not in unsupported:
            unsupported.append(block_type)
    if not unsupported:
        return
    safe_blocks = [b for b in unsupported if _BLOCK_ID_RE.fullmatch(b)][:3]
    reasons = [classify_unsupported_block(b, unavailable) for b in unsupported]
    reason = "gpu_vlm" if "gpu_vlm" in reasons else ("missing_dep" if "missing_dep" in reasons else "unsupported_block")
    code = f"unsupported_workflow_block|reason={reason}"
    if safe_blocks:
        code += "|blocks=" + ",".join(safe_blocks)
    raise DownloadError(code, 422)


MAX_RESPONSE = 1024 * 1024
ACTIVE_ID = "rf_cloud_active"
_ACTIVE_FILE = hashlib.sha256(ACTIVE_ID.encode()).hexdigest() + ".json"
# Match the pinned engine's WorkflowStore limits and compact UTF-8 encoding.
MAX_DOCUMENT = 256 * 1024
MAX_TOTAL = 768 * 1024
MAX_WORKFLOWS = 32
_IDENTIFIER = re.compile(r"[A-Za-z0-9_-]{1,128}")
_ERRORS = {400: "invalid_request", 401: "unauthorized", 403: "forbidden",
           404: "not_found", 429: "rate_limited"}


class DownloadError(Exception):
    def __init__(self, code, status):
        super().__init__(code)
        self.code, self.status = code, status


def _identifier(value):
    return isinstance(value, str) and _IDENTIFIER.fullmatch(value) is not None


def _path(body, listing):
    allowed = {"workspace", "api_key"}
    if not listing:
        allowed.update(("workflow_id", "workflow_version", "draft"))
    if not isinstance(body, dict) or body.keys() - allowed or not _identifier(body.get("workspace")):
        raise DownloadError("invalid_request", 400)
    path = f"/{body['workspace']}/workflows"
    if listing:
        return path
    identifier = body.get("workflow_id")
    version, draft = body.get("workflow_version", ""), body.get("draft", False)
    if (not _identifier(identifier) or type(draft) is not bool
            or (version != "" and (draft or not _identifier(version)))):
        raise DownloadError("invalid_request", 400)
    params = {"workflow_version": version} if version else ({"draft": "true"} if draft else {})
    return path + "/" + identifier + ("?" + urlencode(params) if params else "")


def _read(path, key):
    # Fixed host and no redirects, including redirects within roboflow.com.
    try:
        context = ssl.create_default_context()
        bundle = "/etc/ssl/certs/ca-certificates.crt"
        if os.path.isfile(bundle):
            context.load_verify_locations(cafile=bundle)
        with closing(http.client.HTTPSConnection("api.roboflow.com", timeout=15, context=context)) as conn:
            conn.request("GET", path, headers={"Authorization": "Bearer " + key, "Accept": "application/json"})
            response = conn.getresponse()
            if response.status in _ERRORS:
                raise DownloadError(_ERRORS[response.status], response.status)
            if response.status != 200:
                raise DownloadError("cloud_unavailable", 502)
            length = response.length
            if length is not None and length > MAX_RESPONSE:
                raise DownloadError("too_large", 413)
            raw = response.read(MAX_RESPONSE + 1)
    except (OSError, http.client.HTTPException):
        raise DownloadError("cloud_unavailable", 503) from None
    if len(raw) > MAX_RESPONSE:
        raise DownloadError("too_large", 413)
    if length is not None and len(raw) != length:
        raise DownloadError("cloud_unavailable", 502)
    return json.loads(raw)


def _name(workflow, fallback):
    name = workflow.get("name")
    if isinstance(name, str):
        name = name.strip()[:256]
        if name and name.isprintable():
            return name
    return fallback


def _summary(workflow):
    if not isinstance(workflow, dict):
        raise ValueError
    slug, identifier = workflow.get("url"), workflow.get("id")
    if not _identifier(slug):
        slug = identifier
    if not _identifier(slug):
        raise ValueError
    return {"id": identifier if _identifier(identifier) else slug,
            "name": _name(workflow, slug), "url": slug}


def _definition(workflow, identifier):
    if not isinstance(workflow, dict):
        raise ValueError
    # The API selects the requested version in config. lastVersionConfig can
    # refer to a different version and must never be used as a substitute.
    config = workflow.get("config", workflow)
    if isinstance(config, str):
        config = json.loads(config)
    if not isinstance(config, dict):
        raise ValueError
    specification = config.get("specification", config if "config" in workflow else None)
    if not isinstance(specification, dict) or not isinstance(specification.get("steps"), list):
        raise ValueError
    slug = workflow.get("url")
    return {"name": _name(workflow, slug if _identifier(slug) else identifier),
            "specification": specification}


def _check_output(value, secrets):
    # Check decoded strings including dictionary keys before the caller can
    # return a summary to the browser or persist a definition to appdata.
    if isinstance(value, str):
        value.encode("utf-8")
        if any(secret in value for secret in secrets):
            raise ValueError
    elif isinstance(value, dict):
        for key, item in value.items():
            if (key.lower().replace("_", "") in {"apikey", "roboflowapikey", "apitoken", "authorization"}
                    and item and not (isinstance(item, str) and item.startswith("$inputs."))):
                raise ValueError
            _check_output(key, secrets)
            _check_output(item, secrets)
    elif isinstance(value, list):
        for item in value:
            _check_output(item, secrets)
    elif isinstance(value, float) and not math.isfinite(value):
        raise ValueError


def _credentials(values, body):
    supplied, saved = body.get("api_key", ""), values.get("roboflow_api_key", "")
    token = values.get("api_token", "")
    if not isinstance(supplied, str) or not isinstance(saved, str) or not isinstance(token, str):
        raise DownloadError("invalid_request", 400)
    key = (supplied.strip(" ") or saved).strip(" ")
    if not key or key == token.strip():
        raise DownloadError("key_required", 400)
    protected = {key, saved.strip(), token.strip()} - {""}
    if (not re.fullmatch(r"[!-~]{1,512}", key)
            or any(body.get(field) in protected for field in ("workspace", "workflow_id", "workflow_version"))):
        raise DownloadError("invalid_request", 400)
    return key, protected


def fetch(values, body, *, listing=False):
    """List available workflows or download one definition with a one-use or saved key."""
    path = _path(body, listing)
    key, protected = _credentials(values, body)
    try:
        payload = _read(path, key)
        if not isinstance(payload, dict) or payload.get("status", "ok") != "ok":
            raise ValueError
        if listing:
            if not isinstance(payload.get("workflows"), list):
                raise ValueError
            result = {"workflows": [_summary(w) for w in payload["workflows"]]}
        else:
            result = _definition(payload.get("workflow"), body["workflow_id"])
        _check_output(result, protected)
        return result
    except (ValueError, RecursionError):
        raise DownloadError("invalid_workflow", 502) from None


def _json(value):
    return json.dumps(value, ensure_ascii=False, separators=(",", ":"), allow_nan=False)


def validate_config(values):
    """Validate effective app settings without making requests or echoing passwords."""
    if not isinstance(values, dict):
        raise DownloadError("invalid_request", 400)
    body = {"draft": values.get("roboflow_draft", False)}
    for field in ("workspace", "workflow_id", "workflow_version"):
        value = values.get("roboflow_" + field, "")
        if not isinstance(value, str):
            raise DownloadError("invalid_request", 400)
        body[field] = value.strip()
    if not body["workspace"]:
        raise DownloadError("workspace_required", 400)
    if not body["workflow_id"]:
        raise DownloadError("workflow_required", 400)
    _path(body, False)
    _credentials(values, body)
    limit = values.get("max_workflow_steps", 128)
    if type(limit) is not int or limit < 1:
        raise DownloadError("invalid_request", 400)

    parameters = values.get("workflow_parameters", "{}")
    try:
        if isinstance(parameters, str):
            parameters = json.loads(parameters)
        if not isinstance(parameters, dict):
            raise ValueError
        _json(parameters).encode("utf-8")
    except (TypeError, ValueError, RecursionError):
        raise DownloadError("invalid_parameters", 400) from None

    source = values.get("video_source", "camera")
    if source not in ("camera", "rtsp"):
        raise DownloadError("invalid_video_source", 400)
    reference = values.get("rtsp_url", "")
    if not isinstance(reference, str):
        raise DownloadError("invalid_rtsp_url", 400)
    if source == "rtsp":
        try:
            parsed = urlsplit(reference.strip())
            if (parsed.scheme not in ("rtsp", "rtsps") or not parsed.hostname or parsed.port == 0
                    or not reference.isprintable() or any(char.isspace() for char in reference.strip())):
                raise ValueError
        except ValueError:
            raise DownloadError("invalid_rtsp_url", 400) from None
    return body


def _encode_document(doc):
    if (not isinstance(doc, dict) or set(doc) != {"id", "name", "config"}
            or doc["id"] != ACTIVE_ID or not isinstance(doc["name"], str)
            or not isinstance(doc["config"], str)):
        raise DownloadError("invalid_workflow", 422)
    try:
        raw = _json(doc).encode("utf-8")
    except (ValueError, TypeError, RecursionError):
        raise DownloadError("invalid_workflow", 422) from None
    if len(raw) > MAX_DOCUMENT:
        raise DownloadError("too_large", 413)
    return raw


def prepare_document(values, *, app_id=None):
    """Download a definition without changing the active workflow or configuration."""
    workflow = fetch(values, validate_config(values))
    spec = workflow.get("specification")
    if not isinstance(spec, dict):
        raise DownloadError("invalid_workflow", 422)
    for field in ("inputs", "steps", "outputs"):
        items = spec.get(field, [])
        if not isinstance(items, list) or any(not isinstance(item, dict) for item in items):
            raise DownloadError("invalid_workflow", 422)
    images = [item.get("name") for item in spec.get("inputs", [])
              if item.get("type") in ("WorkflowImage", "InferenceImage")]
    if len(images) != 1 or not isinstance(images[0], str) or not images[0].strip():
        raise DownloadError("single_image_required", 422)
    if len(spec.get("steps", [])) > values.get("max_workflow_steps", 128):
        raise DownloadError("too_large", 413)
    if spec.get("dynamic_blocks_definitions"):
        raise DownloadError(
            "unsupported_workflow_block|reason=custom_python" if app_id else "unsupported_workflow",
            422,
        )
    if any(not isinstance(step.get("type"), str) or not step["type"].strip() for step in spec.get("steps", [])):
        raise DownloadError("unsupported_workflow", 422)
    if app_id:
        validate_supported_blocks(spec, app_id)
    try:
        doc = {"id": ACTIVE_ID, "name": workflow["name"], "config": _json({"specification": spec})}
    except (KeyError, TypeError, ValueError, RecursionError):
        raise DownloadError("invalid_workflow", 422) from None
    _encode_document(doc)
    return doc


@contextmanager
def _directory(app_id):
    # Open every component relative to an already opened parent. A path in
    # appdata may be controlled by an installed app, even while it is stopped.
    flags = os.O_DIRECTORY | os.O_RDONLY | os.O_NOFOLLOW
    root = Path(os.path.abspath(paths.APPDATA_DIR))
    fd = os.open(root.anchor, flags)
    try:
        for component in (*root.parts[1:], app_id, "workflows"):
            try:
                child = os.open(component, flags, dir_fd=fd)
            except FileNotFoundError:
                try:
                    os.mkdir(component, 0o700, dir_fd=fd)
                    os.fsync(fd)
                except FileExistsError:
                    pass
                child = os.open(component, flags, dir_fd=fd)
            os.close(fd)
            fd = child
        yield fd
    finally:
        os.close(fd)


def _check_storage(directory, size):
    count = total = 0
    previous = None
    with os.scandir(directory) as entries:
        for item in entries:
            if not re.fullmatch(r"[0-9a-f]{64}\.json", item.name):
                continue
            info = item.stat(follow_symlinks=False)
            if not stat.S_ISREG(info.st_mode):
                raise DownloadError("storage_unavailable", 503)
            count += 1
            total += info.st_size
            if count > MAX_WORKFLOWS or total > MAX_TOTAL or info.st_size > MAX_DOCUMENT:
                raise DownloadError("storage_limit", 413)
            if item.name == _ACTIVE_FILE:
                previous = info.st_size
    if (previous is None and count == MAX_WORKFLOWS) or total - (previous or 0) + size > MAX_TOTAL:
        raise DownloadError("storage_limit", 413)


def save_document(app_id, doc):
    """Atomically replace only the active snapshot. The caller owns the lifecycle gate."""
    if not isinstance(app_id, str) or not paths.valid_app_id(app_id):
        raise DownloadError("invalid_request", 400)
    raw = _encode_document(doc)
    try:
        with _directory(app_id) as directory:
            _check_storage(directory, len(raw))
            temporary = ".workflow-" + token_hex(16) + ".tmp"
            flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW
            fd = os.open(temporary, flags, 0o600, dir_fd=directory)
            try:
                with os.fdopen(fd, "wb") as handle:
                    handle.write(raw)
                    handle.flush()
                    os.fsync(handle.fileno())
                os.replace(temporary, _ACTIVE_FILE, src_dir_fd=directory, dst_dir_fd=directory)
                temporary = None
                os.fsync(directory)
            finally:
                if temporary is not None:
                    os.unlink(temporary, dir_fd=directory)
    except OSError as exc:
        if exc.errno in (errno.ENOSPC, errno.EDQUOT, errno.EFBIG):
            raise DownloadError("storage_limit", 413) from None
        raise DownloadError("storage_unavailable", 503) from None
