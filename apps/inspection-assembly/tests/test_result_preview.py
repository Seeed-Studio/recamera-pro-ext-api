"""The picture in the "View results" window of the App Center."""
import glob
import re
import sys
import time
from pathlib import Path

import cv2
import numpy as np
import pytest

APP_DIR = Path(__file__).parents[1]
sys.path.insert(0, str(APP_DIR))
try:
    import result_preview
    from core_inspection.config import apply_defaults
    from core_inspection.overlay import PENDING_COLOR
    from core_inspection.rules import Verdict
finally:
    sys.path.remove(str(APP_DIR))

OK, NG = Verdict("OK", "fine", ()), Verdict("NG", "2 defects", ())
STALE_S = 0.5


@pytest.fixture
def preview(monkeypatch):
    instance = result_preview.ResultPreview(STALE_S)
    instance.headers, instance.encoded = [], 0
    draw, encode = result_preview.draw, result_preview.encode_jpeg

    def spy_draw(frame, detections, verdict, header):
        instance.headers.append((verdict.verdict, header))
        return draw(frame, detections, verdict, header)

    def spy_encode(image):
        instance.encoded += 1
        return encode(image)

    monkeypatch.setattr(result_preview, "draw", spy_draw)
    monkeypatch.setattr(result_preview, "encode_jpeg", spy_encode)
    return instance


def offer(preview, verdict=OK, age=0.0):
    preview.offer(np.full((480, 640, 3), 128, np.uint8), [], verdict,
                  time.monotonic() - age)


def get(preview, etag=None):
    return preview.respond(f"pipeline_id={preview.pipeline_id}&output=original", etag)


def is_placeholder(jpeg):
    image = cv2.imdecode(np.frombuffer(jpeg, np.uint8), cv2.IMREAD_COLOR)
    expected = cv2.imread(result_preview.PLACEHOLDER)
    return np.abs(image[:300].astype(int) - expected[:300]).mean() < 3


def test_nothing_is_encoded_until_someone_looks(preview):
    for _ in range(50):
        offer(preview)
    assert preview.encoded == 0


def test_picture_carries_the_verdict_and_the_time_it_was_taken(preview):
    offer(preview, NG, age=0.2)
    status, headers, jpeg = get(preview)
    assert status == 200 and not is_placeholder(jpeg)
    [(verdict, header)] = preview.headers
    assert verdict == "NG"
    assert re.match(r"\d{4}-\d\d-\d\d \d\d:\d\d:\d\d \| 2 defects", header)
    # The firmware accepts only this form.
    assert re.fullmatch(r'"[0-9a-f]{32}:[0-9]{1,20}:original"', headers["ETag"])


def test_old_ok_picture_is_replaced_even_if_the_browser_has_it(preview):
    offer(preview, OK)
    _, headers, _ = get(preview)
    assert get(preview, headers["ETag"])[0] == 304      # still current
    time.sleep(STALE_S + 0.05)
    status, stale_headers, jpeg = get(preview, headers["ETag"])
    assert status == 200 and is_placeholder(jpeg)
    assert get(preview, stale_headers["ETag"])[0] == 304
    offer(preview, NG)
    status, _, jpeg = get(preview, stale_headers["ETag"])
    assert status == 200 and not is_placeholder(jpeg)   # back at once


def test_before_the_first_picture(preview):
    status, _, jpeg = get(preview)
    assert status == 200 and is_placeholder(jpeg)


def test_reason_for_no_picture_is_shown_as_soon_as_it_is_known():
    reason = [""]
    preview = result_preview.ResultPreview(STALE_S, problem=lambda: reason[0])
    offer(preview, OK, age=STALE_S * 2)
    _, headers, plain = get(preview)
    reason[0] = "cam: no keyframe in 30 s, so there is no result."
    status, _, jpeg = get(preview, headers["ETag"])
    assert status == 200 and is_placeholder(jpeg) and jpeg != plain


def test_a_picture_that_was_already_old_is_never_shown(preview):
    offer(preview, OK, age=STALE_S * 2)
    assert is_placeholder(get(preview)[2])


def test_many_windows_do_not_encode_more_often(preview):
    end, asked = time.monotonic() + 1.2, 0
    while time.monotonic() < end:
        offer(preview)
        get(preview)
        asked += 1
        time.sleep(0.005)
    assert asked > 30 and preview.encoded <= 3


def test_request_from_an_earlier_run_or_for_another_output_is_refused(preview):
    offer(preview)
    assert preview.respond("pipeline_id=" + "0" * 32 + "&output=original", None)[0] == 409
    assert preview.respond(f"pipeline_id={preview.pipeline_id}&output=x", None)[0] == 404
    assert preview.respond("", None)[0] == 409


def test_runtime_hands_over_each_verdict_without_encoding():
    class Detector:
        accelerator = "rknn"

        def detect(self, frame):
            return []

    app = result_preview.PreviewingInspectionApp(apply_defaults({
        "sources": [{"stream_id": "cam", "uri": "rtsp://x/y", "kind": "rtsp"}],
        "model": {"path": "m.rknn", "accelerator": "rknn", "input_size": [32, 32]},
        "classes": ["spur"], "modbus": {"enabled": False}}), detector=Detector())
    source = app.sources[0]
    taken = time.monotonic_ns()
    source._queue.put((np.eye(32, dtype=np.uint8)[..., None].repeat(3, 2) * 255,
                       type("Meta", (), {"stream_id": "cam", "frame_id": 1, "width": 32,
                                         "height": 32, "capture_ns": taken})()))
    assert app.process_once(source)
    assert app.result_preview._latest[0] == taken / 1e9
    source.error = "cam: no keyframe in 30 s"
    assert app.result_preview._problem() == source.error
    assert app.result_preview._latest[3].verdict == "OK"
    assert app.preview._jpeg is None and app.result_preview._jpeg == b""


def border(jpeg):
    return cv2.imdecode(np.frombuffer(jpeg, np.uint8), cv2.IMREAD_COLOR)[240, 1].astype(int)


def test_result_that_does_not_reach_the_plc_is_not_shown_as_ok(preview):
    problem = [""]
    preview._port = lambda: (502, problem[0])
    offer(preview, OK)
    assert np.abs(border(get(preview)[2]) - PENDING_COLOR).max() > 60
    problem[0] = "in use"
    assert np.abs(border(get(preview)[2]) - PENDING_COLOR).max() < 30      # at once
    assert preview.headers[-1] == ("PENDING", "port 502 in use, not on the PLC")
    problem[0] = "not available"
    get(preview)
    assert preview.headers[-1] == ("PENDING", "port 502 not available, not on the PLC")
    problem[0] = ""
    assert np.abs(border(get(preview)[2]) - PENDING_COLOR).max() > 60


def fonts():
    return [f for f in (result_preview.FONT, *glob.glob(
        "/usr/share/fonts/**/NotoSansCJK-Regular.ttc", recursive=True)) if Path(f).is_file()]


@pytest.mark.parametrize("chinese", [True, False])
def test_model_classes_and_warnings_are_always_below_the_picture(monkeypatch, chinese):
    if chinese:
        pytest.importorskip("PIL")
        if not fonts():
            pytest.skip("no Chinese font here")
        monkeypatch.setattr(result_preview, "FONT", fonts()[0])
    else:
        monkeypatch.setattr(result_preview, "FONT", "/missing.ttf")
    made = []
    real = result_preview.footer
    monkeypatch.setattr(result_preview, "footer", lambda *a: made.append(a) or real(*a))
    shown = result_preview.ResultPreview(STALE_S, model="steel/1", classes=("crazing", "划痕"))
    empty = cv2.imdecode(np.frombuffer(get(shown)[2], np.uint8), cv2.IMREAD_COLOR)
    offer(shown, OK)
    picture = cv2.imdecode(np.frombuffer(get(shown)[2], np.uint8), cv2.IMREAD_COLOR)
    assert made == [("steel/1", ("crazing", "划痕"), 0, "", 640)]      # drawn once
    for image in (empty, picture):
        assert image.shape[0] > 480 + 80 and image[480:].max() > 200
    assert np.abs(empty[484:].astype(int) - picture[484:]).mean() < 3
    conflict = real("steel/1", ("crazing",), 502, "in use", 640)
    assert conflict.shape[0] >= picture.shape[0] - 480 + 2 * 22     # says what to do
    assert conflict[:22, :, 0].max() < 150 < conflict[:22, :, 2].max()      # yellow


def test_without_a_chinese_font_the_english_text_is_complete(monkeypatch):
    monkeypatch.setattr(result_preview, "FONT", "/missing.ttf")
    written = []
    monkeypatch.setattr(cv2, "putText", lambda image, text, *_: written.append(text))
    result_preview.footer("应用自带 bundled (x)", ("open", "short"), 502, "in use", 640)
    text = " ".join(written)
    assert text.isascii() and "Model: bundled (x) Finds: open, short A part must be" in text
    assert text.startswith("Port 502 is in use by another app.")


def test_a_long_class_list_is_wrapped_and_complete():
    class Font:
        def getlength(self, text):
            return 8 * len(text)

    text = "能识别 Finds: " + ", ".join(f"class_{i}" for i in range(80))
    rows = result_preview.wrap(text, Font(), 624)
    assert all(len(row) * 8 <= 624 for row in rows)
    assert " ".join(rows).replace(" ", "") == text.replace(" ", "")


def test_unusable_picture_is_shown_without_a_result(preview):
    offer(preview, Verdict("PENDING", "picture unusable", (), pending_reason="picture_unusable"))
    _, _, jpeg = get(preview)
    image = cv2.imdecode(np.frombuffer(jpeg, np.uint8), cv2.IMREAD_COLOR)
    border = image[240, 1].astype(int)      # green for OK, red for NG
    assert not is_placeholder(jpeg)
    assert np.abs(border - PENDING_COLOR).max() < 30


@pytest.mark.parametrize("uri, delay_check, noted", [
    ("rtsp://cam/1", False, True),
    ("rtsp://cam/1", True, False),
    ("rtsp://127.0.0.1:5554/live/1", False, True),
])
def test_picture_and_health_say_when_delay_is_not_checked(uri, delay_check, noted):
    class Detector:
        accelerator = "rknn"

    app = result_preview.PreviewingInspectionApp(apply_defaults({
        "sources": [{"stream_id": "cam", "uri": uri, "kind": "rtsp",
                     "delay_check": delay_check}],
        "model": {"path": "m.rknn", "accelerator": "rknn", "input_size": [32, 32]},
        "classes": ["spur"], "modbus": {"enabled": False}}), detector=Detector())
    assert ("delay not checked" in app._delay_note()) is noted
    assert app.health()["delay_unchecked"] == ([] if delay_check else ["cam"])
