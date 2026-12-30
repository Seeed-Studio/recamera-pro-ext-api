"""
Offline unit tests for the audio sources -- focus: `AiAsrAudioSource`
(official ALSA `ai_asr` path) command assembly + registry selection.

Run:  uv run pytest kit/adapters/test_audio_source.py   (from repo root)

No device, no real audio: subprocess.Popen is monkeypatched with an in-memory
fake, so nothing ever touches /dev/snd. Constructors never open a device.
"""
import os
import socket
import sys
import tempfile

_HERE = os.path.dirname(os.path.abspath(__file__))
_ROOT = os.path.dirname(os.path.dirname(_HERE))
if _ROOT not in sys.path:
    sys.path.insert(0, _ROOT)

from kit.adapters import audio_source as A
from kit.adapters import registry
from kit.adapters.audio_source import (AiAsrAudioSource, RtspAudioSource,
                                       AlsaTakeoverSource, PcmFrame,
                                       AudioDeviceBusy, DEFAULT_AUDIO_FILTER)


# --- fakes ------------------------------------------------------------------- #
class _FakeStdout:
    def __init__(self, data: bytes):
        self._buf = bytearray(data)

    def read(self, n: int = -1) -> bytes:
        if n is None or n < 0:
            out, self._buf = bytes(self._buf), bytearray()
            return out
        out = bytes(self._buf[:n])
        del self._buf[:n]
        return out

    def close(self):
        pass


class _FakeStderr:
    def __init__(self, data: bytes = b""):
        self._buf = bytearray(data)

    def read(self, n: int = -1) -> bytes:
        if n is None or n < 0:
            out, self._buf = bytes(self._buf), bytearray()
            return out
        out = bytes(self._buf[:n])
        del self._buf[:n]
        return out

    def close(self):
        pass


class _FakeProc:
    def __init__(self, stdout_data=b"", stderr_data=b""):
        self.stdout = _FakeStdout(stdout_data)
        self.stderr = _FakeStderr(stderr_data)
        self._terminated = False

    def poll(self):
        return None if not self._terminated else 0

    def send_signal(self, *a):
        self._terminated = True

    def wait(self, timeout=None):
        return 0

    def kill(self):
        self._terminated = True


def _patch_popen(monkey_data):
    """Return a fake Popen factory. `monkey_data` is a list consumed in Popen
    call order (arecord first, then ffmpeg). Each entry: (stdout_bytes, stderr).
    """
    calls = {"cmds": []}
    seq = list(monkey_data)

    def _factory(cmd, **kw):
        calls["cmds"].append(cmd)
        stdout_data, stderr_data = seq.pop(0) if seq else (b"", b"")
        return _FakeProc(stdout_data, stderr_data)

    return _factory, calls


# --- command assembly (pure, no subprocess) ---------------------------------- #
def test_command_assembly_defaults():
    """Default: native 4ch arecord from ai_asr, ffmpeg pan ch0 + loudnorm."""
    src = AiAsrAudioSource()
    assert src.device == "ai_asr"
    assert src.capture_rate == 16000        # dsnoop slave is fixed 16k
    assert src.capture_ch == 4              # native 4ch (ch0=Mic1..ch3=Ref)
    assert src.mic_channel == 0

    arec = src._arecord_cmd()
    assert arec == ["arecord", "-D", "ai_asr", "-f", "S16_LE",
                    "-r", "16000", "-c", "4", "-t", "raw", "-q", "-"], arec

    fg = src._ffmpeg_filtergraph()
    # deterministic Mic1 selection (NOT an average) + loudnorm gain preserved
    assert fg == "pan=mono|c0=c0,loudnorm=I=-16:TP=-1.5", fg
    assert src.audio_filter == DEFAULT_AUDIO_FILTER

    ff = src._ffmpeg_cmd()
    assert ff[:9] == ["ffmpeg", "-loglevel", "error", "-nostdin",
                      "-f", "s16le", "-ar", "16000", "-ac"], ff
    assert "-af" in ff and fg in ff
    assert ff[-7:] == ["-ac", "1", "-ar", "16000", "-f", "s16le", "-"], ff
    assert src._needs_ffmpeg() is True
    print("PASS test_command_assembly_defaults (arecord 4ch | ffmpeg pan+loudnorm)")


def test_mic_channel_override():
    """mic_channel selects a different hw channel in the pan filter."""
    src = AiAsrAudioSource(mic_channel=1)     # Mic 2
    assert src._ffmpeg_filtergraph().startswith("pan=mono|c0=c1,"), \
        src._ffmpeg_filtergraph()
    print("PASS test_mic_channel_override (pan c0=c1)")


def test_gain_disabled_still_pans():
    """Filter off but 4ch capture -> ffmpeg still needed (channel selection)."""
    src = AiAsrAudioSource(audio_filter="none")
    assert src.audio_filter is None
    assert src._ffmpeg_filtergraph() == "pan=mono|c0=c0"  # pan only, no loudnorm
    assert src._needs_ffmpeg() is True
    print("PASS test_gain_disabled_still_pans (pan only, no ffmpeg skip)")


def test_mono_capture_unity_skips_ffmpeg():
    """capture_ch=1 + unity gain -> arecord already mono 16k -> no ffmpeg hop."""
    src = AiAsrAudioSource(capture_ch=1, audio_filter="off")
    assert src._needs_ffmpeg() is False
    arec = src._arecord_cmd()
    assert arec[7:9] == ["-c", "1"], arec       # asks plug for 1ch downmix
    print("PASS test_mono_capture_unity_skips_ffmpeg (arecord-direct, no ffmpeg)")


def test_custom_filter_passthrough():
    """Operator override filter is passed through verbatim after the pan."""
    src = AiAsrAudioSource(audio_filter="dynaudnorm=f=150:g=11")
    assert src._ffmpeg_filtergraph() == "pan=mono|c0=c0,dynaudnorm=f=150:g=11"
    print("PASS test_custom_filter_passthrough")


# --- open()/read() with mocked subprocess ------------------------------------ #
def test_open_read_frames_mocked():
    """Mocked arecord|ffmpeg pipeline yields 16k mono PcmFrames of chunk size."""
    src = AiAsrAudioSource()                      # default -> uses ffmpeg
    chunk = src._chunk_bytes                       # 100ms @ 16k mono S16 = 3200
    assert chunk == 3200, chunk
    payload = bytes(chunk * 3)                     # 3 chunks of silence
    factory, calls = _patch_popen([(b"", b""),     # arecord: not read directly
                                   (payload, b"")])  # ffmpeg: the tail we read
    orig = A.subprocess.Popen
    orig_which = A.shutil.which
    A.subprocess.Popen = factory
    A.shutil.which = lambda name: "/usr/bin/" + name   # pretend tools present
    try:
        with src as s:
            f1 = s.read()
            f2 = s.read()
            assert isinstance(f1, PcmFrame)
            assert f1.rate == 16000 and f1.ch == 1
            assert len(f1.pcm) == chunk and len(f2.pcm) == chunk
        # two Popen calls: arecord then ffmpeg, in order
        assert len(calls["cmds"]) == 2, calls["cmds"]
        assert calls["cmds"][0][0] == "arecord"
        assert calls["cmds"][1][0] == "ffmpeg"
    finally:
        A.subprocess.Popen = orig
        A.shutil.which = orig_which
    print("PASS test_open_read_frames_mocked (2-stage pipe -> 16k mono frames)")


def test_open_permission_error_raises_busy():
    """arecord permission failure -> actionable AudioDeviceBusy (root/audio grp)."""
    src = AiAsrAudioSource(capture_ch=1, audio_filter="off")  # arecord-only path
    factory, _ = _patch_popen([
        (b"", b"arecord: main:831: audio open error: No such file or directory")])
    orig = A.subprocess.Popen
    orig_which = A.shutil.which
    A.subprocess.Popen = factory
    A.shutil.which = lambda name: "/usr/bin/" + name
    try:
        raised = None
        try:
            src.open()
        except AudioDeviceBusy as e:
            raised = e
        assert raised is not None, "expected AudioDeviceBusy on permission error"
        assert "audio" in str(raised).lower() and "root" in str(raised).lower()
    finally:
        A.subprocess.Popen = orig
        A.shutil.which = orig_which
    print("PASS test_open_permission_error_raises_busy (root/audio guidance)")


# --- registry selection ------------------------------------------------------ #
def _clear_env():
    for k in ("RECAMERA_AUDIO_SOCK", "RECAMERA_ADAPTER_PREFER"):
        os.environ.pop(k, None)


def test_registry_default_is_ai_asr():
    """No official broker -> default selection is the ai_asr official path."""
    _clear_env()
    os.environ["RECAMERA_AUDIO_SOCK"] = "/nonexistent/audio.sock.absent"
    registry.capabilities(refresh=True)
    src = registry.select_audio_source()          # default prefer
    assert isinstance(src, AiAsrAudioSource), type(src)
    rtsp = registry.select_audio_source(prefer="rtsp")
    assert isinstance(rtsp, RtspAudioSource), type(rtsp)
    alsa = registry.select_audio_source(prefer="alsa")
    assert isinstance(alsa, AlsaTakeoverSource), type(alsa)
    _clear_env()
    print("PASS test_registry_default_is_ai_asr (ai_asr default; rtsp/alsa opt-in)")


def test_registry_audio_socket_is_unknown_until_explicit_opt_in():
    """A filesystem audio socket stays UNKNOWN; prefer=official must opt in."""
    _clear_env()
    from kit.adapters.official import OfficialPcmSource
    with tempfile.TemporaryDirectory(prefix="audio-sock-") as directory:
        endpoint = os.path.join(directory, "audio.sock")
        server = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        server.bind(endpoint)
        os.environ["RECAMERA_AUDIO_SOCK"] = endpoint
        registry.capabilities(refresh=True)
        src = registry.select_audio_source()
        assert isinstance(src, AiAsrAudioSource), type(src)

        os.environ["RECAMERA_ADAPTER_PREFER"] = "official"
        registry.capabilities(refresh=True)
        forced = registry.select_audio_source()
        assert isinstance(forced, OfficialPcmSource), type(forced)
        server.close()
    _clear_env()
    registry.capabilities(refresh=True)
    print("PASS test_registry_audio_socket_is_unknown_until_explicit_opt_in "
          "(socket probe stays workaround; prefer=official selects OfficialPcmSource)")


if __name__ == "__main__":
    import pytest
    raise SystemExit(pytest.main([__file__]))


def test_read_returns_end_of_stream_when_the_owner_closes_mid_read():
    """Closing a source from another thread must not raise into the reader.

    Owner teardown is now the normal path that closes the microphone (the voice
    loop never closes it itself), and it runs on a DIFFERENT thread from the one
    parked in `read()`. That reader must see a clean end of stream -- a torn
    read is a shutdown, not a crash -- for both the subprocess-backed sources
    and the in-memory one.
    """
    import threading
    import time
    import wave

    import numpy as np

    # -- in-memory WAV source: close() nulls the buffer -------------------- #
    path = os.path.join(tempfile.mkdtemp(), "race.wav")
    pcm = (np.sin(np.arange(16000 * 4) * 0.05) * 8000).astype(np.int16)
    with wave.open(path, "wb") as handle:
        handle.setnchannels(1)
        handle.setsampwidth(2)
        handle.setframerate(16000)
        handle.writeframes(pcm.tobytes())

    source = A.WavFileAudioSource(path, realtime=True)
    source.open()
    failures = []
    stop = threading.Event()

    def reader():
        try:
            while not stop.is_set():
                if source.read() is None:
                    return
        except BaseException as exc:                       # noqa: BLE001
            failures.append(exc)

    worker = threading.Thread(target=reader, daemon=True)
    worker.start()
    time.sleep(0.25)                       # let it park inside read()
    source.close()                         # owner teardown, other thread
    worker.join(5.0)
    stop.set()
    assert failures == [], failures
    assert not worker.is_alive()
    assert source.read() is None

    # -- subprocess-backed source: close() clears the Popen ----------------- #
    rtsp = RtspAudioSource("rtsp://example.invalid/live", chunk_ms=100)
    rtsp._proc = A.subprocess.Popen(                        # noqa: SLF001
        [sys.executable, "-c",
         "import sys,time; sys.stdout.buffer.write(b'\\0'*4000); "
         "sys.stdout.buffer.flush(); time.sleep(30)"],
        stdout=A.subprocess.PIPE, stderr=A.subprocess.PIPE)
    try:
        chunk = rtsp.read() or rtsp.read()
        assert chunk is not None, "the fake subprocess produced no audio"
    finally:
        rtsp.close()
    assert rtsp.read() is None


# --- AiVqeAudioSource (v1.3.x AEC/VQE PCMs) --------------------------------- #
def test_vqe_defaults_and_channel_profiles():
    """ai_asr_vqe defaults to 2ch, ai_kws_vqe to 1ch, ai_main_vqe to 2ch; no loudnorm."""
    asr = A.AiVqeAudioSource()
    assert asr.device == "ai_asr_vqe"
    assert asr.capture_ch == 2
    assert asr.capture_rate == 16000
    assert asr.audio_filter is None
    assert asr._needs_ffmpeg() is False
    assert asr._arecord_cmd() == [
        "arecord", "-D", "ai_asr_vqe", "-f", "S16_LE",
        "-r", "16000", "-c", "2", "-t", "raw", "-q", "-",
    ]

    kws = A.AiVqeAudioSource("ai_kws_vqe")
    assert kws.capture_ch == 1
    assert kws.audio_filter is None
    assert kws._needs_ffmpeg() is False
    assert kws._arecord_cmd()[7:9] == ["-c", "1"]

    main = AiAsrAudioSource.from_vqe("ai_main_vqe")
    assert isinstance(main, A.AiVqeAudioSource)
    assert main.device == "ai_main_vqe"
    assert main.capture_ch == 2


def test_vqe_stereo_duplicated_extracts_clean_mono_without_ffmpeg(monkeypatch):
    """ai_asr_vqe 2ch S16_LE extracts exact ch0 mono samples with zero ffmpeg hop."""
    import struct

    src = A.AiVqeAudioSource("ai_asr_vqe", chunk_ms=10)
    n_samples = 160  # 10 ms @ 16 kHz
    # Interleaved stereo: ch0 = 100..259, ch1 = -100..-259
    interleaved = b"".join(struct.pack("<hh", 100 + i, -(100 + i)) for i in range(n_samples))
    expected_mono = b"".join(struct.pack("<h", 100 + i) for i in range(n_samples))

    factory, calls = _patch_popen([(interleaved * 2, b"")])
    monkeypatch.setattr(A.subprocess, "Popen", factory)
    monkeypatch.setattr(A.shutil, "which", lambda name: "/usr/bin/" + name)

    with src as s:
        assert s.using_vqe is True
        assert s.active_device == "ai_asr_vqe"
        f1 = s.read()
        f2 = s.read()
        assert f1 is not None and f2 is not None
        assert f1.rate == 16000 and f1.ch == 1
        assert f1.n_samples == n_samples
        assert f1.pcm == expected_mono
        assert f2.pcm == expected_mono
    assert src.using_vqe is False
    assert len(calls["cmds"]) == 1
    assert calls["cmds"][0][0] == "arecord"


def test_vqe_kws_mono_direct_without_ffmpeg(monkeypatch):
    """ai_kws_vqe 1ch S16_LE streams directly without channel extraction or ffmpeg."""
    import struct

    src = A.AiVqeAudioSource("ai_kws_vqe", chunk_ms=10)
    n_samples = 160
    mono_pcm = b"".join(struct.pack("<h", 500 + i) for i in range(n_samples))

    factory, calls = _patch_popen([(mono_pcm, b"")])
    monkeypatch.setattr(A.subprocess, "Popen", factory)
    monkeypatch.setattr(A.shutil, "which", lambda name: "/usr/bin/" + name)

    with src as s:
        frame = s.read()
        assert frame is not None
        assert frame.pcm == mono_pcm
        assert frame.rate == 16000 and frame.ch == 1
    assert len(calls["cmds"]) == 1


def test_vqe_explicit_audio_filter_enables_ffmpeg(monkeypatch):
    """Opting into an audio_filter uses arecord | ffmpeg pan + filter."""
    src = A.AiVqeAudioSource("ai_asr_vqe", audio_filter="highpass=f=80")
    assert src._needs_ffmpeg() is True
    assert src._ffmpeg_filtergraph() == "pan=mono|c0=c0,highpass=f=80"

    chunk = src._chunk_bytes
    factory, calls = _patch_popen([(b"", b""), (b"\x01\x00" * (chunk // 2), b"")])
    monkeypatch.setattr(A.subprocess, "Popen", factory)
    monkeypatch.setattr(A.shutil, "which", lambda name: "/usr/bin/" + name)

    with src as s:
        frame = s.read()
        assert frame is not None and len(frame.pcm) == chunk
    assert [c[0] for c in calls["cmds"]] == ["arecord", "ffmpeg"]


def test_vqe_missing_pcm_fails_closed_by_default(monkeypatch):
    """Old firmware lacking ai_asr_vqe raises AudioDeviceNotFound (no silent raw fallback)."""
    src = A.AiVqeAudioSource("ai_asr_vqe")
    factory, calls = _patch_popen([(
        b"",
        b"ALSA lib pcm.c:2664:(snd_pcm_open_noupdate) Unknown PCM ai_asr_vqe\n"
        b"arecord: main:831: audio open error: No such file or directory\n",
    )])
    monkeypatch.setattr(A.subprocess, "Popen", factory)
    monkeypatch.setattr(A.shutil, "which", lambda name: "/usr/bin/" + name)

    raised = None
    try:
        src.open()
    except A.AudioDeviceNotFound as exc:
        raised = exc
    assert raised is not None, "expected AudioDeviceNotFound when VQE PCM is absent"
    assert raised.code == "vqe_pcm_unavailable"
    assert "fallback_raw=True" in str(raised)
    assert src.using_vqe is False
    assert len(calls["cmds"]) == 1


def test_vqe_explicit_fallback_raw_warns_and_uses_ai_asr(monkeypatch, caplog):
    """Only explicit fallback_raw=True falls back to raw ai_asr with a warning."""
    import logging
    import struct

    src = A.AiVqeAudioSource("ai_asr_vqe", chunk_ms=10, fallback_raw=True)
    n_samples = 160
    # 4ch raw fallback: ch0 = 777, ch1..ch3 = 0
    raw_4ch = b"".join(struct.pack("<hhhh", 777, 0, 0, 0) for _ in range(n_samples))
    expected = b"".join(struct.pack("<h", 777) for _ in range(n_samples))

    factory, calls = _patch_popen([
        (b"", b"ALSA lib pcm.c:2664:(snd_pcm_open_noupdate) Unknown PCM ai_asr_vqe\n"),
        (raw_4ch, b""),
    ])
    monkeypatch.setattr(A.subprocess, "Popen", factory)
    monkeypatch.setattr(A.shutil, "which", lambda name: "/usr/bin/" + name)

    with caplog.at_level(logging.WARNING, logger="recamera.adapters.audio"):
        with src as s:
            assert s.using_vqe is False
            assert s.active_device == "ai_asr"
            frame = s.read()
            assert frame is not None
            assert frame.pcm == expected
            assert frame.ch == 1 and frame.rate == 16000

    assert len(calls["cmds"]) == 2
    assert calls["cmds"][0][2] == "ai_asr_vqe"
    assert calls["cmds"][1][2] == "ai_asr"
    assert calls["cmds"][1][7:9] == ["-c", "4"]
    assert any("falling back to raw non-AEC" in rec.message for rec in caplog.records)


def test_vqe_permission_error_does_not_fallback_even_with_flag(monkeypatch):
    """/dev/snd permission failure must raise AudioDeviceBusy, not silently fallback."""
    src = A.AiVqeAudioSource("ai_asr_vqe", fallback_raw=True)
    factory, calls = _patch_popen([(
        b"",
        b"ALSA lib confmisc.c:1281:(snd_func_refer) Cannot get card index for 0\n"
        b"arecord: main:831: audio open error: Permission denied\n",
    )])
    monkeypatch.setattr(A.subprocess, "Popen", factory)
    monkeypatch.setattr(A.shutil, "which", lambda name: "/usr/bin/" + name)

    raised = None
    try:
        src.open()
    except AudioDeviceBusy as exc:
        raised = exc
    assert raised is not None
    assert len(calls["cmds"]) == 1


def test_vqe_validation_and_registry_selection():
    """Invalid device/channel args & known raw PCMs raise ConfigurationError; registry supports VQE."""
    from kit.errors import ConfigurationError

    for bad_kw in (
        {"device": ""},
        {"device": "-Dinjected"},
        {"device": "unknown_custom_pcm"},
        {"device": "ai_asr", "capture_ch": 4},  # M08: known raw PCM rejected
        {"device": "ai_kws_vqe", "mic_channel": 1},
        {"device": "ai_asr_vqe", "fallback_raw": "yes"},
        {"device": "ai_asr_vqe", "open_timeout": 0},
    ):
        try:
            A.AiVqeAudioSource(**bad_kw)
            raise AssertionError(f"expected ConfigurationError for {bad_kw}")
        except ConfigurationError:
            pass

    _clear_env()
    os.environ["RECAMERA_AUDIO_SOCK"] = "/nonexistent/audio.sock.absent"
    registry.capabilities(refresh=True)
    vqe = registry.select_audio_source(prefer="ai_asr_vqe")
    assert isinstance(vqe, A.AiVqeAudioSource)
    assert vqe.device == "ai_asr_vqe"
    kws = registry.select_audio_source(prefer="ai_kws_vqe")
    assert isinstance(kws, A.AiVqeAudioSource)
    assert kws.device == "ai_kws_vqe" and kws.capture_ch == 1
    _clear_env()


def test_vqe_ffmpeg_spawn_failure_cleans_up_arecord(monkeypatch):
    """M06 regression: exception when starting ffmpeg terminates already-spawned arecord."""
    spawned: list[_FakeProc] = []

    def popen_fail_second(cmd, **kw):
        if cmd[0] == "arecord":
            proc = _FakeProc(b"", b"")
            spawned.append(proc)
            return proc
        raise OSError("ffmpeg spawn failed")

    monkeypatch.setattr(A.subprocess, "Popen", popen_fail_second)
    monkeypatch.setattr(A.shutil, "which", lambda name: "/usr/bin/" + name)

    src = A.AiVqeAudioSource("ai_asr_vqe", audio_filter="highpass=f=80")
    try:
        src.open()
        raise AssertionError("expected OSError from ffmpeg spawn")
    except OSError:
        pass
    assert len(spawned) == 1
    assert spawned[0]._terminated is True
    assert src._arecord is None and src._proc is None


def test_vqe_startup_probe_times_out_and_reaps_stalled_process(monkeypatch):
    """M07 regression: stalled arecord times out within open_timeout and terminates child."""
    import time
    from kit.errors import TransportError

    # Real subprocess that sleeps without emitting stdout.
    src = A.AiVqeAudioSource(
        "ai_kws_vqe",
        arecord_bin=sys.executable,
        open_timeout=0.15,
    )
    monkeypatch.setattr(
        src,
        "_arecord_cmd",
        lambda: [sys.executable, "-c", "import time; time.sleep(10)"],
    )
    t0 = time.monotonic()
    raised = None
    try:
        src.open()
    except TransportError as exc:
        raised = exc
    elapsed = time.monotonic() - t0
    assert raised is not None and raised.code == "startup_timeout"
    assert elapsed < 1.5
    assert src._arecord is None and src.using_vqe is False


def test_vqe_mixed_permission_and_unknown_text_does_not_fallback(monkeypatch):
    """M08 regression: permission error in arecord takes precedence over missing-PCM text."""
    src = A.AiVqeAudioSource("ai_asr_vqe", fallback_raw=True)
    factory, calls = _patch_popen([(
        b"",
        b"Permission denied; Unknown PCM ai_asr_vqe\n",
    )])
    monkeypatch.setattr(A.subprocess, "Popen", factory)
    monkeypatch.setattr(A.shutil, "which", lambda name: "/usr/bin/" + name)

    raised = None
    try:
        src.open()
    except AudioDeviceBusy as exc:
        raised = exc
    assert raised is not None
    assert len(calls["cmds"]) == 1


def test_partial_read_owner_close_returns_clean_eof_for_asr_and_vqe():
    """R2 M03 regression: closing mid-partial-read returns None instead of ValueError."""
    import threading

    class _GatedPartialStdout:
        def __init__(self):
            self.first_read_done = threading.Event()
            self.resume = threading.Event()
            self.closed = False
            self._reads = 0

        def read(self, n=-1):
            if self.closed:
                raise ValueError("I/O operation on closed file")
            self._reads += 1
            if self._reads == 1:
                self.first_read_done.set()
                self.resume.wait(timeout=2.0)
                return b"\x00" * min(4, n)
            if self.closed:
                raise ValueError("I/O operation on closed file")
            return b""

        def close(self):
            self.closed = True

    class _GatedProc:
        def __init__(self):
            self.stdout = _GatedPartialStdout()
            self.stderr = _FakeStderr(b"")
            self.stdin = None

        def poll(self):
            return 0

    for src in (
        AiAsrAudioSource(capture_ch=1, audio_filter="off", chunk_ms=10),
        A.AiVqeAudioSource("ai_kws_vqe", chunk_ms=10),
    ):
        proc = _GatedProc()
        src._arecord = proc
        src._proc = proc
        src._using_vqe = True  # type: ignore[attr-defined]
        results = []
        errors = []

        def reader(s=src):
            try:
                results.append(s.read())
            except BaseException as exc:  # noqa: BLE001
                errors.append(exc)

        t = threading.Thread(target=reader)
        t.start()
        assert proc.stdout.first_read_done.wait(timeout=2.0)
        src.close()
        proc.stdout.resume.set()
        t.join(timeout=2.0)
        assert errors == [], errors
        assert results == [None]
        if isinstance(src, A.AiVqeAudioSource):
            assert src.using_vqe is False


def test_vqe_stderr_thread_start_failure_preserves_original_error(monkeypatch):
    """R3-m01 regression: Thread.start() failure cleans up without raising join-before-start."""
    spawned: list[_FakeProc] = []

    def tracking_popen(cmd, **kw):
        proc = _FakeProc(b"", b"")
        spawned.append(proc)
        return proc

    monkeypatch.setattr(A.subprocess, "Popen", tracking_popen)
    monkeypatch.setattr(A.shutil, "which", lambda name: "/usr/bin/" + name)
    monkeypatch.setattr(
        A.threading.Thread,
        "start",
        lambda self: (_ for _ in ()).throw(RuntimeError("thread unavailable")),
    )

    src = A.AiVqeAudioSource("ai_asr_vqe")
    try:
        src.open()
        raise AssertionError("expected RuntimeError('thread unavailable')")
    except RuntimeError as exc:
        assert "thread unavailable" in str(exc)
    assert len(spawned) == 1 and spawned[0]._terminated is True
