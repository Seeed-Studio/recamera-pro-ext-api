#!/usr/bin/env python3
"""reCamera Pro 质检应用的入口 App。装配检测和表面质检共用这一份。

**走官方那一套，不自建守护进程。** Pro 上一个应用就是 `market/appmgr` 装的一个
tar.gz：`installer.py` 收包验签、`supervisor.py` 托管进程、`activate` 单活切换、
S94 开机恢复上次 active。自写 init 脚本或看门狗的形态，appmgr 的 list 里看不见、
开机不恢复、也不参与单活切换。所以这里只有一个 `App` 子类，由 kit 的 `run_app`
拉起。

**判定链路一行都不在这里写。** 跑的是 `core_inspection.app.InspectionApp`——
Orin(TensorRT) 与 Pi(Hailo) 两个运行镜像的同一个入口类：同一个采集循环、同一个
`VerdictEngine`、同一份 `contracts/mqtt-event.schema.json` 校验、同一张
`contracts/MODBUS.md` 的寄存器表、同一个 `/healthz`。这个文件只做三件事：

    1. 把 appmgr 的 `config.json`（manifest `config_schema`）翻成 core 的配置形状；
    2. 用 kit 的 `App` 生命周期把 `InspectionApp` 的主循环挂进 supervisor；
    3. 把 SIGHUP 热更（`apply:"live"` 的判定阈值）转给正在跑的规则引擎。

    ┌────────────────────────────────────────────────────────────────────┐
    │ kit.run → QualityInspectionApp.run() → core_inspection.app         │
    │   sources[kind=rtsp]      ffmpeg 解 rkipc H.265 子码流              │
    │   backends.rknn           YOLOX-tiny INT8 @ RV1126B NPU            │
    │   core_inspection.rules   缺陷计数 → OK/NG 判定                     │
    │   core_inspection.modbus_server  HR 0-11 原子写 → 线圈 0/1          │
    │   core_inspection.publisher      inspection/{stream_id}/results     │
    │   core_inspection.webui          /healthz /metrics                  │
    └────────────────────────────────────────────────────────────────────┘

`needs_frames = False`：帧不由 kit 的相机通道来，而是 core 自己的采集线程经
ffmpeg 拉 RTSP 子码流（`rtsp_source.py`）。

**随包模型**（装配检测有，表面质检没有）：`.rknn` 安装在本应用目录的 `models/` 下，
manifest 的 `artifacts[]` 声明安装文件。配置里的 `model_path` 只有在用户明确填写时才覆盖
这个随包路径；`model_id` 选用应用中心登记过的模型（`device_model.py`）。
"""
from __future__ import annotations

import json
import logging
import os
import re
import sys
import textwrap
import threading
import time
from contextlib import contextmanager
from urllib.parse import quote

from kit.app import App, run_app

import result_preview
import rtsp_source
from core_inspection.checks import reject_url_as_file
from core_inspection.sources import redact_uri
from device_model import NO_MODEL, DeviceModel, ModelError, NoModel, registered_model

APP_DIR = os.path.dirname(os.path.abspath(__file__))
#: 几个质检应用共用这份代码（清单里的 `x-shares-app`），只有清单不同：名称、消息类型、
#: 默认阈值、有没有随包模型。
with open(os.path.join(APP_DIR, "manifest.json"), encoding="utf-8") as _file:
    MANIFEST = json.load(_file)
APP_ID = MANIFEST["id"]

#: 随包模型。类别的顺序即模型的类别下标顺序。`onnx_sha256` 是产出该 rknn 的 ONNX 的哈希，
#: 事件里的 `model.onnx_sha256` 报的是它：四个平台报同一个值，才能判断两块板跑的是不是同一个
#: 训练产物。没有随包模型的应用在用户选好模型之前只报「没有结果」。
BUNDLED = MANIFEST.get("x-bundled-model", {})
CLASSES = tuple(BUNDLED.get("classes", ()))
ONNX_SHA256 = BUNDLED.get("onnx_sha256", "")
DEFAULT_MODEL_PATH = (os.path.join(APP_DIR, MANIFEST["artifacts"][0]["file"])
                      if CLASSES else "")
LEGACY_MODEL_PATH = (f"/userdata/local/models/{APP_ID}/{os.path.basename(DEFAULT_MODEL_PATH)}"
                     if CLASSES else "")
#: 占位文件只为让固件肯启动没有随包模型的应用，任何情况下都不能拿来判定。
PLACEHOLDERS = {item["sha256"] for item in MANIFEST["artifacts"] if item["id"] == "placeholder"}

DEFAULT_STREAM_URL = "rtsp://127.0.0.1:5554/live/1"

LOG = logging.getLogger(APP_ID)


def resolve_model_path(configured_path: str | None, *, bundled_path: str = DEFAULT_MODEL_PATH,
                       legacy_path: str = LEGACY_MODEL_PATH) -> str:
    """Treat cleared config as absent; migrate only the exact old default."""
    if configured_path is None or not str(configured_path).strip():
        return bundled_path
    configured_path = str(configured_path)
    if (configured_path == legacy_path
            and not os.path.isfile(configured_path)
            and os.path.isfile(bundled_path)):
        LOG.warning("legacy model path %s is absent; using bundled model %s",
                    configured_path, bundled_path)
        return bundled_path
    return configured_path


@contextmanager
def recovery_hint(model_id: str):
    """选用的模型出错时，说清原因和恢复办法。

    启动失败时应用卡片显示的就是日志的最后几行，所以不留调用栈，只留这段话。
    """
    try:
        yield
    except Exception as exc:
        if not model_id:
            raise
        after = (("就会使用随包模型", "uses the bundled model") if CLASSES else
                 ("应用会启动，但没有选好模型之前没有结果",
                  "starts, but gives no result until a model is selected"))
        raise SystemExit(
            f"模型 {model_id} 不能使用：{exc}\n"
            "恢复办法：打开「配置」→「运行时」，清空「已上传的模型」并保存，"
            f"再点应用卡片上的「重试」，{after[0]}。\n"
            f"Model {model_id} cannot be used. To recover, open Configure > Runtime, "
            "clear \"Uploaded model\", save, and select "
            f"Retry on the app card. It then {after[1]}.") from None


class QualityInspectionApp(App):
    """appmgr / supervisor 侧的外壳。业务全在 `core_inspection.app.InspectionApp`。"""

    id = APP_ID
    name = MANIFEST["name"]
    owns_loop = True
    needs_model = False        # 模型不由 kit 加载，见模块 docstring
    needs_frames = False       # 帧由 core 的采集线程经 ffmpeg 拉 RTSP
    postproc = "detect"

    def __init__(self) -> None:
        super().__init__()
        # config_schema 的默认值。`_bind_params` 在 start() 里按 config.json 覆盖，
        # apply:"live" 的项在 SIGHUP 时重新绑定到同名属性上。
        self.model_id = ""
        self.model_path = DEFAULT_MODEL_PATH
        self.stream_url = DEFAULT_STREAM_URL
        self.stream_id = "recamera-pro"
        self.delay_check = True
        self.assembly_file = ""
        self.max_fps = 10.0
        self.min_score = 0.35
        self.min_defects = 1
        self.consecutive_frames = 1
        self.port = 8129
        self.mqtt_host = ""
        self.mqtt_port = 1883
        self.mqtt_topic = ""
        self.mqtt_username = ""
        self.mqtt_password = ""
        self.modbus_enabled = True
        self.modbus_port = 502
        self.modbus_unit_id = 1

        self._model: DeviceModel | None = None
        self._service = None                 # core_inspection.app.InspectionApp
        self._stop = threading.Event()

    # -- 配置 ------------------------------------------------------------- #
    def setup(self, config) -> None:
        super().setup(config)
        # core 侧全用 `logging`，而 root logger 默认只放 WARNING 以上——不装这个，
        # 「连上哪个 broker、Modbus 绑没绑上、源出没出帧」这几条 INFO 一条都不会
        # 落进 supervisor 收的 app.log，验收时只能靠猜。
        if not logging.getLogger().handlers:
            logging.basicConfig(level=logging.INFO, stream=sys.stdout,
                                format="%(asctime)s %(levelname)s %(name)s %(message)s")
        logging.getLogger().setLevel(logging.INFO)

    def _load_assembly(self) -> dict:
        """可选的缺件 / 尺寸配置。缺件比对要按工位标 ROI，通用表单填不了。"""
        path = str(self.assembly_file or "").strip()
        if not path:
            return {}
        if not os.path.isfile(path):
            # 填了路径却没有文件，是部署失误：不要静默退化成「只做检测」，
            # 否则面板上写着开了缺件比对而设备上并没有做。
            raise SystemExit("assembly_file points at %s which does not exist"
                             % path)
        with open(path, encoding="utf-8") as fh:
            data = json.load(fh)
        if not isinstance(data, dict):
            raise SystemExit("assembly_file must hold a JSON object")
        return {k: data[k] for k in ("assembly", "dimension") if k in data}

    def select_model(self) -> DeviceModel:
        """填了 model_id 用登记过的模型，否则用 model_path（默认随包，没有随包就先不判定）。"""
        model_id = str(self.model_id or "").strip()
        if model_id:
            model = registered_model(APP_ID, model_id)
            if model.sha256 in PLACEHOLDERS:
                raise ModelError("this file is the placeholder of the app, not a model. "
                                 "这是应用的占位文件，不是模型。")
            return model
        if not CLASSES:             # 没有随包模型的应用不看 model_path
            return NO_MODEL
        return DeviceModel(path=resolve_model_path(str(self.model_path)), classes=CLASSES,
                           size=640, onnx_sha256=ONNX_SHA256)

    def source_url(self) -> str:
        """取帧地址。密码里直接写的空格换成 %20：地址才合法，写日志时也才能去掉密码。"""
        url = str(self.stream_url).strip()
        if not url.lower().startswith(("rtsp://", "rtsps://")):
            return url              # 本地文件名里的空格要保留
        return re.sub(r"\s", lambda space: quote(space[0]), url)

    def build_config(self) -> dict:
        """appmgr 的扁平 config.json → `contracts/config.schema.json` 的形状。

        翻译层留在这里而不是塞进 core：面板上一个开关叫什么、分几组，是 Pro 应用
        中心的事；core 的配置形状是四个平台共用的契约，不该被某一块板的 UI 带着走。
        """
        from core_inspection.config import infer_kind

        url = self.source_url()
        kind = infer_kind(url)
        try:
            reject_url_as_file(str(self.stream_id), url, kind)
        except ValueError as exc:
            raise SystemExit(f"{exc}. 取帧地址只支持 rtsp:// 地址。") from None
        source = {
            "stream_id": str(self.stream_id),
            "uri": url,
            # 通常是 rkipc 的 RTSP 子码流；指向本地文件时（回放验收）按文件采集。
            "kind": kind,
            "delay_check": bool(self.delay_check),
            "fps": float(self.max_fps),
            "width": int(rtsp_source.DEFAULT_WIDTH),
            "height": int(rtsp_source.DEFAULT_HEIGHT),
        }
        if source["kind"] == "file":
            # 常驻应用喂本地文件（回放验收）时必须循环：不循环的话片子放完
            # `all sources exhausted`，进程正常退出，面板上看起来像应用自己崩了。
            source["loop"] = True
        source.update(self._load_assembly())
        if self._model is None:
            self._model = self.select_model()
        model = self._model
        config = {
            "sources": [source],
            "model": {
                "path": model.path,
                "accelerator": "rknn",
                "input_size": [model.size, model.size],
                # 后处理在这个阈值上就把框丢了，判定引擎再也看不到它们：检测阈值
                # 必须不高于判定用的冻结阈值，否则面板上把 min_score 调到 0.25
                # 以下不会有任何效果，还会安静地多判 OK。
                "score_threshold": min(0.25, float(self.min_score)),
                "nms_threshold": 0.45,
                "onnx_sha256": model.onnx_sha256,
            },
            "classes": list(model.classes),
            "rules": {
                "ng_classes": [],
                "min_score": float(self.min_score),
                "min_defects": max(1, int(self.min_defects)),
                "min_area": 0.0,
                "consecutive_frames": max(1, int(self.consecutive_frames)),
                "ng_on_defect": True,
                "ng_on_missing": True,
                "ng_on_extra": True,
                "ng_on_dimension": True,
            },
            "modbus": {
                "enabled": bool(self.modbus_enabled),
                "bind": "0.0.0.0",
                "port": int(self.modbus_port),
                "unit_id": int(self.modbus_unit_id),
                "heartbeat_interval_s": 1.0,
            },
            # 面板只绑回环：设备上的 nginx 是对外那一层，应用自己的状态口不该
            # 直接暴露在局域网上。
            "web": {"enabled": True, "bind": "127.0.0.1",
                    "port": int(self.port), "preview_fps": 2},
        }
        if self.mqtt_host:
            config["mqtt"] = {
                "host": str(self.mqtt_host),
                "port": int(self.mqtt_port),
                "topic": (str(self.mqtt_topic)
                          or "inspection/{stream_id}/results"),
                "username": str(self.mqtt_username),
                "password": str(self.mqtt_password),
                "qos": 0,
                "retain": False,
            }
        return config

    def on_config_reload(self, config) -> None:
        """SIGHUP。

        manifest 里每一项都是 `apply:"restart"`，所以正常路径下 appmgr 会重启进程
        而不是走这里。保留这个分支是为了「万一被调用到也别把旧规则留着」——但它
        **不能**被当成热更能力来宣传：这个 App 自持主循环（`owns_loop = True`），
        跑在 `InspectionApp.run()` 里，从不调 kit 的 `tick()`，而 kit 的 SIGHUP
        处理器只置一个 `_reload_flag`、由 `tick()` 消费。声明 `apply:"live"` 的
        效果会是「面板上保存成功，设备继续用旧阈值」。
        """
        super().on_config_reload(config)
        service = self._service
        if service is None:
            return
        from core_inspection.rules import Rules

        # `Rules` 是 frozen dataclass：换一个新实例，不是原地改字段。判定器每个
        # stream 一个，都要换到，否则只有一路生效。
        rules = Rules.from_config(self.build_config()["rules"])
        service.rules = rules
        for engine in service.engines.values():
            engine.rules = rules
        LOG.info("rules reloaded: min_score=%s min_defects=%s consecutive=%s",
                 self.min_score, self.min_defects, self.consecutive_frames)

    def model_label(self) -> str:
        """「查看结果」里显示的模型名称。"""
        if self._model is NO_MODEL:
            return "没有选择模型 no model"
        return self._model.model_id or (
            f"应用自带 bundled ({os.path.basename(self._model.path).split('.')[0]})")

    def _install_stop_handlers(self) -> None:
        import signal

        def _stop(_signum, _frame):
            service = self._service
            if service is not None:
                service.request_stop()

        for sig in (signal.SIGTERM, signal.SIGINT):
            try:
                signal.signal(sig, _stop)
            except (ValueError, OSError):
                # 非主线程装不上处理器。装不上就退回默认动作，不是致命的。
                pass

    # -- 应用中心代读的两个端点 ------------------------------------------- #
    def app_center_models(self) -> dict:
        """GET /app-center/models。能答上来，说明当前模型已经推理过一次。"""
        model = self._model
        if model is None or not model.model_id:
            return {"validation": {}}
        return {"validation": {model.model_id: {
            "status": "ready", "sha256": model.sha256, "error": None}}}

    def app_center_runtime(self) -> dict:
        """GET /app-center/workflow-runtime。上位机据此确认新模型在处理画面。"""
        service, model = self._service, self._model
        if service is None or model is None:
            return {"service_only": False, "deployment": {"status": "starting"},
                    "video": None, "latest": None}
        health = service.health()
        # 控制台把 workflow_id 和 error 显示在应用卡片上。
        shown = self.model_label()
        if model is not NO_MODEL:
            shown = textwrap.shorten(f"{shown}: {', '.join(model.classes)}", 160, placeholder=" …")
        deployment = {"status": "running", "target_fps": service.result_preview.fps,
                      "workflow_id": shown}
        problem = service.modbus.problem
        if problem:
            # 卡片只显示前两行，所以先各写一句短的，全文在「详情」里。
            deployment["error"] = {"message": " ".join(
                line.format(port=service.modbus.port)
                for line in (f"Port {{port}} {problem}, not on the PLC.",
                             *result_preview.NOT_READ[problem]))}
        return {
            "service_only": False,
            "deployment": deployment,
            "preview": service.result_preview.describe(),
            "video": None,
            "latest": None,
            "inspection": {
                "model_id": model.model_id,
                "model_sha256": health["model"].get("artifact_sha256", ""),
                "classes": list(model.classes),
                **{key: health[key] for key in (
                    "frames_processed", "inferences", "ng_frames", "inference_ms_avg",
                    "uptime_s")},
                # 画面无效时模型没有推理，对上位机来说和没有画面一样。
                "sources": [{"stream_id": source["stream_id"],
                             "error": source["error"] or health["picture_problem"] or None,
                             "delay_check": source["delay_check"]}
                            for source in health["sources"]],
            },
        }

    # -- 主循环 ----------------------------------------------------------- #
    def prepare_runtime(self) -> None:
        """appmgr 收到「就绪」之前：加载模型并推理一次。

        模型坏了要在这里失败，应用中心才会报启动失败，而不是先报成功再退出。
        """
        from core_inspection.config import apply_defaults, validate

        with recovery_hint(str(self.model_id or "").strip()):
            self._model = self.select_model()
        raw = self.build_config()
        validate(raw)
        config = apply_defaults(raw)

        if self._model is not NO_MODEL and not os.path.isfile(self._model.path):
            raise SystemExit(
                "no model at %s. The configured .rknn path does not exist; "
                "the bundled model is at %s. "
                "配置的模型路径不存在；随包模型位于 %s。"
                % (self._model.path, DEFAULT_MODEL_PATH, DEFAULT_MODEL_PATH))

        from backends.rknn.detector import RknnDetector

        # 取帧口换成 ffmpeg 子进程：设备自带的 OpenCV 打不开 RTSP。采集线程、
        # 丢帧策略、失败重试仍然是 core 的（`rtsp_source.py`）。
        model = config["model"]
        with recovery_hint(self._model.model_id):
            detector = NoModel() if self._model is NO_MODEL else RknnDetector(
                model["path"], classes=tuple(config["classes"]),
                input_size=tuple(model["input_size"]),
                score_threshold=model["score_threshold"],
                nms_threshold=model["nms_threshold"],
                onnx_sha256=model["onnx_sha256"], decoded=self._model.decoded)
            detector.warmup(1)
        self._service = result_preview.PreviewingInspectionApp(
            config, device_name=APP_ID, detector=detector,
            capture_factory=rtsp_source.capture_factory,
            event_type=MANIFEST["x-event-type"], model_label=self.model_label())
        self._service.web.json_routes.update({
            "/app-center/models": self.app_center_models,
            "/app-center/workflow-runtime": self.app_center_runtime})

    def run(self) -> None:
        # supervisor 停应用是 TERM→(15 s)→KILL。kit 不装 TERM 处理器，默认动作
        # 直接终止进程，NPU 句柄、Modbus 监听与采集线程都不走释放路径。接上它，
        # `stop` 就走正常收尾。
        self._install_stop_handlers()
        LOG.info("%s starting: model=%s source=%s modbus=%s", APP_ID,
                 self._model.model_id or os.path.basename(self._model.path) or "none",
                 redact_uri(self.source_url()),
                 "%s:%s" % (self.modbus_port, self.modbus_unit_id)
                 if self.modbus_enabled else "off")
        if self._model is NO_MODEL:
            LOG.warning("no model selected: add one under Workflow models on the app card, then "
                        "enter its ID under Configure > Runtime > Uploaded model")
        try:
            summary = self._service.run()
        finally:
            self._service = None
        # 下次启动失败时，应用卡片会显示日志末尾，所以这里只留一行短的。
        LOG.info("%(app)s stopped: status=%(status)s "
                 "frames=%(frames_processed)s ng=%(ng_frames)s uptime=%(uptime_s)ss",
                 {**summary, "app": APP_ID})

    def finish(self) -> None:
        service = self._service
        if service is not None:
            service.request_stop()
        super().finish()


if __name__ == "__main__":
    run_app(QualityInspectionApp())
