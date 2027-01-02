"""Lost RTP packets of an external camera, with a real ffmpeg.

ffmpeg says so only in its log. Its wording is not an interface, so these tests have to run
with the ffmpeg of every firmware the app supports: put it first in PATH. They are skipped
without ffmpeg.
"""
import base64
import importlib.util
import logging
import re
import shutil
import socket
import struct
import sys
import threading
import time
from pathlib import Path

import pytest

APP_DIR = Path(__file__).parents[1]
sys.path.insert(0, str(APP_DIR))
spec = importlib.util.spec_from_file_location("lost_data_rtsp_source", APP_DIR / "rtsp_source.py")
module = importlib.util.module_from_spec(spec)
spec.loader.exec_module(module)
sys.path.remove(str(APP_DIR))

pytestmark = pytest.mark.skipif(not shutil.which("ffmpeg"), reason="no ffmpeg")
CLIP = Path(__file__).parent / "data" / "plain-i-frames.h265"      # 80 pictures


def rtp_packets(first_number):
    """(number, packet) of the clip, in pieces of up to 1000 bytes."""
    units = [u.rstrip(b"\0") for u in CLIP.read_bytes().split(b"\0\0\1")[1:]]
    number, picture, packets = first_number, 0, []
    for unit in units:
        kind = unit[0] >> 1 & 63
        pieces = [unit]
        if len(unit) > 1000:
            body = [unit[i:i + 1000] for i in range(2, len(unit), 1000)]
            pieces = [bytes([unit[0] & 0x81 | 49 << 1, unit[1],
                             (i == 0) << 7 | (i == len(body) - 1) << 6 | kind]) + part
                      for i, part in enumerate(body)]
        for i, piece in enumerate(pieces):
            last = kind < 32 and i == len(pieces) - 1
            packets.append((number & 0xFFFF, struct.pack(
                ">BBHII", 0x80, last << 7 | 96, number & 0xFFFF, picture * 9000, 7) + piece))
            number += 1
        picture += kind < 32
    return packets


class Camera:
    """An RTSP server for one client at a time. It sends what `change` makes of the packets."""

    def __init__(self, change=lambda packets: packets, first_number=100, audio_gap=0):
        self.audio_gap = audio_gap          # leaves out every n-th audio packet
        self.packets = change(rtp_packets(first_number))
        self.server = socket.create_server(("127.0.0.1", 0))
        self.url = f"rtsp://admin:s3cret@127.0.0.1:{self.server.getsockname()[1]}/ch1"
        threading.Thread(target=self.serve, daemon=True).start()

    def serve(self):
        sets = {u[0] >> 1 & 63: base64.b64encode(u.rstrip(b"\0")).decode()
                for u in CLIP.read_bytes().split(b"\0\0\1")[1:5]}
        sdp = ("v=0\r\no=- 0 0 IN IP4 0.0.0.0\r\ns=x\r\nt=0 0\r\nm=video 0 RTP/AVP 96\r\n"
               "a=rtpmap:96 H265/90000\r\n"
               f"a=fmtp:96 sprop-vps={sets[32]}; sprop-sps={sets[33]}; sprop-pps={sets[34]}\r\n"
               "a=control:video\r\nm=audio 0 RTP/AVP 8\r\na=control:audio\r\n")
        audio = 0
        try:
            client, _ = self.server.accept()
            with client:
                while request := client.recv(4096).decode():
                    number = re.search(r"CSeq: (\d+)", request)[1]
                    head = f"RTSP/1.0 200 OK\r\nCSeq: {number}\r\nSession: 1\r\n"
                    if request.startswith("DESCRIBE"):
                        head += f"Content-Type: application/sdp\r\nContent-Length: {len(sdp)}\r\n"
                    elif request.startswith("SETUP"):
                        audio |= "/audio" in request
                        channels = "2-3" if "/audio" in request else "0-1"
                        head += f"Transport: RTP/AVP/TCP;unicast;interleaved={channels}\r\n"
                    client.sendall((head + "\r\n"
                                    + (sdp if request.startswith("DESCRIBE") else "")).encode())
                    if request.startswith("PLAY"):
                        for i, (_, packet) in enumerate(self.packets):
                            if audio and (not self.audio_gap or i % self.audio_gap):
                                sound = struct.pack(">BBHII", 0x80, 8, i, i * 160, 9) + bytes(160)
                                client.sendall(b"$\2" + struct.pack(">H", len(sound)) + sound)
                            client.sendall(b"$\0" + struct.pack(">H", len(packet)) + packet)
                            time.sleep(0.002)
                        client.recv(4096)       # stays connected
        except OSError:
            pass                                # the client has left


def watch(camera):
    """How many pictures came, and the error that ended the connection."""
    capture = module.FfmpegCapture(camera.url, width=64, height=48, read_timeout_s=4)
    pictures = 0
    try:
        capture.wait_first_frame()
        while True:
            capture.read()
            pictures += 1
    except module.SourceError as exc:
        return pictures, str(exc)
    finally:
        capture.close()


LOST = "the network lost video data"
SILENT = "no video data for 4 s"            # everything arrived, the camera sends no more


def swap(packets, at, distance):
    packets = packets.copy()
    packets.insert(at + distance, packets.pop(at))
    return packets


def renumber(packets, at, number):
    return packets[:at] + [(number + i & 0xFFFF,
                            p[:2] + struct.pack(">H", number + i & 0xFFFF) + p[4:])
                           for i, (_, p) in enumerate(packets[at:])]


@pytest.mark.parametrize("change, first_number", [
    (lambda p: p, 100),
    (lambda p: p, 65510),                           # the numbers wrap around
    (lambda p: swap(p, 60, 1), 100),                # out of order
    (lambda p: swap(p, 60, 4), 65500),
    (lambda p: p[:60] + p[57:58] + p[60:], 100),    # an old packet once more
], ids=["plain", "wrap", "swapped", "late-at-wrap", "repeated"])
def test_complete_video_is_not_reported_as_lost(caplog, change, first_number):
    pictures, error = watch(Camera(change, first_number))
    assert error == SILENT and pictures > 65            # the decoder keeps the last few
    assert "s3cret" not in caplog.text


@pytest.mark.parametrize("change", [
    lambda p: p[:60] + p[61:],
    lambda p: p[:60] + p[90:],
    lambda p: renumber(p, 60, 30000),       # starts again without a new connection
    lambda p: renumber(p, 60, 5),
    lambda p: renumber(p, 60, 1060 + 40000),    # ffmpeg takes what comes after for old packets
], ids=["one", "many", "restart-higher", "restart-lower", "more-than-half-the-numbers"])
def test_lost_data_ends_the_connection(caplog, change):
    started = time.monotonic()
    pictures, error = watch(Camera(change, 1000))
    assert error == LOST and pictures < 60
    assert time.monotonic() - started < 4       # does not wait for the read timeout
    assert "s3cret" not in caplog.text + error and "127.0.0.1" not in error


@pytest.mark.parametrize("missed", [0, 10, 40])
def test_time_counts_from_the_first_data_not_from_the_first_keyframe(missed):
    """Otherwise waiting for a keyframe looks like late pictures, and the app reconnects."""
    camera = Camera(lambda packets: [
        (n, p) for n, p in packets if struct.unpack(">I", p[4:8])[0] >= missed * 9000])
    capture = module.FfmpegCapture(camera.url, width=64, height=48, read_timeout_s=10)
    try:
        # Pictures 0 and 50 are keyframes, and there are ten per second.
        assert capture.read().time_s == pytest.approx((50 - missed) / 10 if missed else 0, abs=0.25)
    finally:
        capture.close()


def test_lost_sound_does_not_end_the_connection():
    pictures, error = watch(Camera(audio_gap=10))
    assert error == SILENT and pictures > 65


def test_lost_picture_data_next_to_sound_is_noticed():
    assert watch(Camera(lambda p: p[:60] + p[61:], audio_gap=10))[1] == LOST


def test_loss_is_noticed_while_the_log_cannot_be_written():
    """The App Center may stop reading the log of the app."""
    import io
    stuck = threading.Event()

    class Stuck(logging.Handler):
        def emit(self, record):
            stuck.wait(20)

    handler = Stuck()
    module.LOG.addHandler(handler)
    try:
        lost = threading.Event()
        lines = b"".join(b"[h264 @ 0x1] [error] bad %d\n" % i for i in range(500))
        reader = threading.Thread(target=module.log_errors, args=(
            io.BytesIO(lines + b"[rtsp @ 0x1] [warning] RTP: missed 1 packets\n"), lost))
        reader.start()
        reader.join(5)
        assert not reader.is_alive() and lost.is_set()
    finally:
        stuck.set()
        module.LOG.removeHandler(handler)
        module.LOG_LINES.join()


def test_repeated_lines_count_and_are_logged_once(caplog):
    """ffmpeg would merge them into "Last message repeated"; the command turns that off."""
    import io
    late = b"[rtsp @ 0x1] [warning] RTP: dropping old packet received too late\n"
    for lines, expected in ((1, False), (3, True)):
        lost = threading.Event()
        module.log_errors(io.BytesIO(late * lines + b"[h264 @ 0x1] [error] bad\n" * 9), lost)
        assert lost.is_set() is expected
    module.LOG_LINES.join()
    assert caplog.text.count("bad") == 2


@pytest.mark.xfail(strict=True, reason="ffmpeg takes the packet after number 0 for the first one")
def test_loss_right_after_number_zero_is_not_noticed():
    """Known limit, see the README: one loss in 65536 on average."""
    camera = Camera(lambda p: p[:61] + p[62:], first_number=65536 - 60)
    assert camera.packets[60][0] == 0
    assert watch(camera)[1] == LOST
