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
import textwrap
import threading
import time
import uuid
from urllib.parse import parse_qs

from core_inspection.app import InspectionApp
from core_inspection.overlay import draw, encode_jpeg
from rtsp_source import is_local_stream

PLACEHOLDER = os.path.join(os.path.dirname(os.path.abspath(__file__)),
                           "no_new_picture.png")
OUTPUT = "original"     # 控制台对这个名字不做额外处理


def clock(captured_mono: float) -> str:
    wall = time.time() - (time.monotonic() - captured_mono)
    return time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(wall))


class ResultPreview:
    fps = 2         # 每秒最多编码几次，也是告诉控制台的取图频率

    def __init__(self, stale_s: float, note=lambda: "", problem=lambda: "") -> None:
        self.pipeline_id = uuid.uuid4().hex     # 每次启动都变，旧的 ETag 随之失效
        self._stale_s = float(stale_s)
        self._note = note           # 画面上要一并说明的话
        self._problem = problem     # 没有新画面的原因
        self._latest = None         # (拍摄时刻, 画面, 检测框, 判定)
        self._lock = threading.Lock()
        self._shown = (None, None, None)    # 缓存里的图：(是否新画面, 拍摄时刻, 原因)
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
        if self._shown == (fresh, captured, problem):
            return
        if fresh:
            shown_fresh, shown_captured, _ = self._shown
            if (shown_fresh and self._fresh(shown_captured)
                    and time.monotonic() - self._encoded_at < 1.0 / self.fps):
                return
            _, frame, detections, verdict = latest
            image = draw(frame, detections, verdict,
                         f"{clock(captured)}{self._note()} | {verdict.reason}")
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
        self._jpeg = encode_jpeg(image)
        self._shown = (fresh, captured, problem)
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

    def __init__(self, *args, **kwargs) -> None:
        super().__init__(*args, **kwargs)
        self.result_preview = ResultPreview(self.modbus.stale_frame_s, self._delay_note,
                                            self._source_problem)
        self.web.raw_routes["/app-center/workflow-preview"] = self.result_preview.respond

    def _delay_note(self) -> str:
        """外部摄像头查不了延迟时，在画面上说明。相机自己的码流不需要查。"""
        for source in self.sources:
            if (source.spec.kind == "rtsp" and not is_local_stream(source.spec.uri)
                    and source.stats()["delay_check"] in ("off", "unavailable")):
                return " | delay not checked"
        return ""

    def _source_problem(self) -> str:
        return next((source.error for source in self.sources if source.error), "")

    def _maybe_preview(self, frame, detections, verdict, inference_ms) -> None:
        self.result_preview.offer(frame, detections, verdict, self._last_verdict_mono)
