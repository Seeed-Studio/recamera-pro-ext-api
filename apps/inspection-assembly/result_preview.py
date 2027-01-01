"""应用中心「查看结果」窗口里的画面：最近一次判定，带结论和拍摄时间。

只在有人看的时候编码：推理线程每帧只留一个引用，画框和压 JPEG 都在收到请求时做，
并且限制频率，多开几个窗口也不会多编码。

画面不新了就换成「没有新画面」。控制台收到「没有变化」时会一直留着上一张图，所以
断流后不能再回 304 或旧图，否则窗口会停在一张旧的合格画面上。判断标准与 Modbus
线圈清零相同，从拍摄时刻算起。

对外的登录校验由相机的 nginx 和应用中心完成，这里只监听回环。
"""
from __future__ import annotations

import os
import re
import textwrap
import threading
import time
import uuid
from urllib.parse import parse_qs

import numpy as np

from core_inspection.app import InspectionApp
from core_inspection.overlay import draw, encode_jpeg
from core_inspection.rules import Verdict

PLACEHOLDER = os.path.join(os.path.dirname(os.path.abspath(__file__)),
                           "no_new_picture.png")
OUTPUT = "original"     # 控制台对这个名字不做额外处理
FONT = "/oem/usr/share/SourceHanSansCN.ttf"     # 固件自带，OpenCV 画不了中文
WARNINGS = (
    "画面里必须有工件：没有工件也可能判为合格。请关掉画面上的时间和文字，否则盖住镜头也可能判为合格。",
    "A part must be in the picture: without one, the result can still be OK. Turn off the time "
    "and text on the picture, or a covered lens can be judged OK too.")
NOT_ON_PLC = Verdict("PENDING", "", ())


NOT_READ = {    # 按 `ModbusService.problem`
    "in use": (
        "{port} 端口正被另一个应用使用，PLC 读到的不是本应用的结果。请在应用中心停止另一个质检应用，"
        "本应用几秒后自动恢复。",
        "Port {port} is in use by another app. The PLC does not read the results of this app. Stop "
        "the other inspection app in the App Center; this app then recovers within a few seconds."),
    "not available": (
        "{port} 端口暂时打不开，PLC 读不到本应用的结果。应用会自动重试；一直不恢复时，请重启应用，"
        "原因在应用日志里。",
        "Port {port} cannot be opened. The PLC does not read the results of this app. The app keeps "
        "trying. If that does not help, restart the app; the log gives the reason."),
}
GREY, YELLOW = (235, 235, 235), (255, 210, 60)      # RGB


def footer(model: str, classes: tuple, port: int, problem: str, width: int):
    """画面下面的说明：端口冲突、当前模型、它能识别的类别、使用前提。返回 BGR 图。"""
    names = ", ".join(classes)
    lines = [(line.format(port=port), YELLOW) for line in NOT_READ.get(problem, ())]
    lines += [(f"模型 Model: {model}", GREY), (f"能识别 Finds: {names}", GREY)]
    lines += [(line, GREY) for line in WARNINGS]
    try:
        from PIL import Image, ImageDraw, ImageFont
        font = ImageFont.truetype(FONT, 16)
    except (ImportError, OSError):      # 没有字库时只写英文
        import cv2

        rows = [(row, color) for line, color in lines
                for row in textwrap.wrap(re.sub(r"[\u2e80-\uffef]+ ?", "", line), 70)
                if not re.search(r"[\u2e80-\uffef]{9}", line)]
        image = np.full((len(rows) * 22 + 12, width, 3), 32, np.uint8)
        for i, (row, color) in enumerate(rows):
            cv2.putText(image, row, (8, 22 + 22 * i), cv2.FONT_HERSHEY_SIMPLEX, 0.5,
                        color[::-1], 1, cv2.LINE_AA)
        return image
    rows = [(row, color) for line, color in lines for row in wrap(line, font, width - 16)]
    image = Image.new("RGB", (width, len(rows) * 22 + 12), (32, 32, 32))
    pen = ImageDraw.Draw(image)
    for i, (row, color) in enumerate(rows):
        pen.text((8, 4 + 22 * i), row, font=font, fill=color)
    return np.asarray(image)[..., ::-1]


def wrap(text: str, font, width: int) -> list[str]:
    """按实际宽度换行。英文在空格处断开，中文在字间断开。"""
    rows, row = [], ""
    for piece in re.findall(r"[\u2e80-\uffef]|[^\s\u2e80-\uffef]+\s*|\s+", text):
        if row and font.getlength(row + piece.rstrip()) > width:
            rows.append(row.rstrip())
            row = ""
        row += piece
    return [*rows, row.rstrip()]


def clock(captured_mono: float) -> str:
    wall = time.time() - (time.monotonic() - captured_mono)
    return time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(wall))


class ResultPreview:
    fps = 2         # 每秒最多编码几次，也是告诉控制台的取图频率

    def __init__(self, stale_s: float, note=lambda: "", problem=lambda: "",
                 port=lambda: (0, ""), model: str = "", classes: tuple = ()) -> None:
        self.pipeline_id = uuid.uuid4().hex     # 每次启动都变，旧的 ETag 随之失效
        self._stale_s = float(stale_s)
        self._note = note           # 画面上要一并说明的话
        self._problem = problem     # 没有新画面的原因
        self._port = port           # Modbus 端口，和 PLC 为什么读不到（读得到时为空）
        self._model = (model, classes)
        self._footer = (None, None)     # ((端口, 问题, 宽度), 图)
        self._latest = None         # (拍摄时刻, 画面, 检测框, 判定)
        self._lock = threading.Lock()
        self._shown = (None, None, None, None)     # 缓存里的图：(是否新画面, 拍摄时刻, 原因, 端口)
        self._jpeg = b""
        self._seq = 0
        self._encoded_at = 0.0

    def offer(self, frame, detections, verdict, captured_mono: float) -> None:
        self._latest = (captured_mono, frame, detections, verdict)

    def describe(self) -> dict:
        """workflow-runtime 里的 `preview` 段。"""
        return {"pipeline_id": self.pipeline_id,
                "outputs": [{"id": OUTPUT, "name": "检测画面 / Inspection"}]}

    def _fresh(self, captured_mono: float) -> bool:
        return time.monotonic() - captured_mono <= self._stale_s

    def _render(self) -> None:
        """需要时重新编码。调用方持有锁。"""
        latest = self._latest
        captured = latest[0] if latest else None
        fresh = captured is not None and self._fresh(captured)
        problem = "" if fresh else self._problem()
        port = self._port()
        if self._shown == (fresh, captured, problem, port):
            return
        if fresh:
            shown_fresh, shown_captured, _, shown_port = self._shown
            if (shown_fresh and shown_port == port and self._fresh(shown_captured)
                    and time.monotonic() - self._encoded_at < 1.0 / self.fps):
                return
            _, frame, detections, verdict = latest
            header = f"{clock(captured)}{self._note()} | {verdict.reason}"
            if port[1]:     # 结论没有送到 PLC，不能显示成合格或不合格
                verdict, header = NOT_ON_PLC, "port %s %s, not on the PLC" % port
            image = draw(frame, detections, verdict, header)
        else:
            import cv2

            image = cv2.imread(PLACEHOLDER)
            if captured is not None:
                cv2.putText(image, f"Last picture: {clock(captured)}", (150, 330),
                            cv2.FONT_HERSHEY_SIMPLEX, 0.6, (200, 200, 200), 1,
                            cv2.LINE_AA)
            for i, line in enumerate(textwrap.wrap(problem, 66)[:5]):
                cv2.putText(image, line, (20, 370 + 22 * i), cv2.FONT_HERSHEY_SIMPLEX,
                            0.5, (200, 200, 200), 1, cv2.LINE_AA)
        key = (*port, image.shape[1])
        if self._footer[0] != key:
            self._footer = (key, footer(*self._model, *key))
        self._jpeg = encode_jpeg(np.vstack((image, self._footer[1])))
        self._shown = (fresh, captured, problem, port)
        self._seq += 1
        self._encoded_at = time.monotonic()

    def respond(self, query: str, if_none_match: str | None
                ) -> tuple[int, dict[str, str], bytes]:
        """GET /app-center/workflow-preview?pipeline_id=…&output=…"""
        wanted = parse_qs(query)
        if wanted.get("pipeline_id") != [self.pipeline_id]:
            return 409, {}, b""
        if wanted.get("output") != [OUTPUT]:
            return 404, {}, b""
        with self._lock:
            self._render()
            jpeg, seq = self._jpeg, self._seq
        headers = {"ETag": f'"{self.pipeline_id}:{seq}:{OUTPUT}"'}
        if if_none_match == headers["ETag"]:
            return 304, headers, b""
        return 200, {**headers, "Content-Type": "image/jpeg"}, jpeg


class PreviewingInspectionApp(InspectionApp):
    """core 的检测流程，只把固定频率的预览编码换成按需编码。"""

    def __init__(self, *args, model_label: str = "", **kwargs) -> None:
        super().__init__(*args, **kwargs)
        self.result_preview = ResultPreview(self.modbus.stale_frame_s, self._delay_note,
                                            self._source_problem,
                                            lambda: (self.modbus.port, self.modbus.problem),
                                            model_label, tuple(self.config["classes"]))
        self.web.raw_routes["/app-center/workflow-preview"] = self.result_preview.respond

    def _delay_note(self) -> str:
        """查不了延迟时，在画面上说明。"""
        for source in self.sources:
            if (source.spec.kind == "rtsp"
                    and source.stats()["delay_check"] in ("off", "unavailable")):
                return " | delay not checked"
        return ""

    def _source_problem(self) -> str:
        return next((source.error for source in self.sources if source.error), "")

    def _maybe_preview(self, frame, detections, verdict, inference_ms) -> None:
        self.result_preview.offer(frame, detections, verdict, self._last_verdict_mono)
