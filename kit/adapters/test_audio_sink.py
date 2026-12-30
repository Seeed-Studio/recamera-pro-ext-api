"""Offline unit tests for `kit.adapters.audio_sink` (no audio hardware required)."""
from __future__ import annotations

import struct
import sys
import threading
import time
import wave
from types import SimpleNamespace

import pytest

from kit.adapters import _audio_alsa as S
from kit.adapters.audio_sink import (
    AlsaSubprocessBackend,
    AlsaSubprocessSession,
    AudioPriority,
    AudioSink,
    FocusPolicy,
    PlaybackBackend,
    PlaybackSession,
    adapt_pcm_channels,
    load_wav_pcm,
)
from kit.errors import (
    AdapterError,
    ConfigurationError,
    DeviceControlError,
    InputValidationError,
    ResourceBusyError,
    ResourceTimeoutError,
    TransportError,
)


class _FakeClock:
    def __init__(self, start: float = 100.0) -> None:
        self._now = start
        self._lock = threading.Lock()

    def __call__(self) -> float:
        with self._lock:
            return self._now

    def advance(self, delta: float) -> None:
        with self._lock:
            self._now += delta


class _FakeSession(PlaybackSession):
    def __init__(
        self,
        backend: "_FakeBackend",
        *,
        write_gate: threading.Event | None = None,
        finish_gate: threading.Event | None = None,
        fail_on_write: bool = False,
    ) -> None:
        self._backend = backend
        self._write_gate = write_gate
        self._finish_gate = finish_gate
        self._fail_on_write = fail_on_write
        self.written = bytearray()
        self.finished = False
        self.aborted = False
        self.started = threading.Event()
        self.finish_entered = threading.Event()
        self.abort_event = threading.Event()

    def write(self, pcm: bytes) -> None:
        self.started.set()
        if self._fail_on_write:
            raise RuntimeError("injected ALSA write error")
        if self._write_gate is not None:
            while not self._write_gate.is_set() and not self.abort_event.is_set():
                self.abort_event.wait(timeout=0.01)
            if self.abort_event.is_set():
                raise RuntimeError("aborted during write")
        self.written.extend(pcm)

    def finish(self) -> None:
        self.finish_entered.set()
        try:
            if self._finish_gate is not None:
                while not self._finish_gate.is_set() and not self.abort_event.is_set():
                    self.abort_event.wait(timeout=0.01)
            self.finished = True
        finally:
            # Release active session count ONLY when physical drain actually finishes.
            self._backend._on_session_end(self)

    def abort(self) -> None:
        self.aborted = True
        self.abort_event.set()
        self._backend._on_session_end(self)


class _FakeBackend(PlaybackBackend):
    def __init__(self) -> None:
        self.lock = threading.Lock()
        self.active_count = 0
        self.max_concurrent = 0
        self.sessions: list[_FakeSession] = []
        self.open_params: list[tuple[str, int, int]] = []
        self.volume = 50
        self.amp_events: list[bool] = []
        self.amp_off_failures_remaining = 0
        self.next_open_gates: list[tuple[threading.Event, threading.Event] | None] = []
        self.next_write_gates: list[threading.Event | None] = []
        self.next_finish_gates: list[threading.Event | None] = []
        self.fail_next_open = False
        self.fail_next_write = False

    def open_playback(self, device: str, sample_rate: int, channels: int) -> PlaybackSession:
        with self.lock:
            if self.fail_next_open:
                self.fail_next_open = False
                raise RuntimeError("injected open failure")
            open_gate = self.next_open_gates.pop(0) if self.next_open_gates else None
            write_gate = self.next_write_gates.pop(0) if self.next_write_gates else None
            finish_gate = self.next_finish_gates.pop(0) if self.next_finish_gates else None
            fail_write = self.fail_next_write
            self.fail_next_write = False
            self.active_count += 1
            self.max_concurrent = max(self.max_concurrent, self.active_count)
            self.open_params.append((device, sample_rate, channels))
            sess = _FakeSession(
                self, write_gate=write_gate, finish_gate=finish_gate, fail_on_write=fail_write
            )
            self.sessions.append(sess)

        if open_gate is not None:
            entered, release = open_gate
            entered.set()
            release.wait(timeout=3.0)
        return sess

    def _on_session_end(self, sess: _FakeSession) -> None:
        with self.lock:
            if not getattr(sess, "_counted_end", False):
                sess._counted_end = True
                self.active_count = max(0, self.active_count - 1)

    def set_volume(self, percent: int) -> None:
        with self.lock:
            self.volume = percent

    def get_volume(self) -> int:
        with self.lock:
            return self.volume

    def set_amp_enabled(self, enabled: bool) -> None:
        with self.lock:
            if not enabled and self.amp_off_failures_remaining > 0:
                self.amp_off_failures_remaining -= 1
                self.amp_events.append(False)
                raise DeviceControlError("injected amixer off failure", operation="audio_sink.set_amp")
            self.amp_events.append(enabled)


# --- Format & WAV adaptation ------------------------------------------------- #
def test_adapt_pcm_channels_mono_to_stereo_and_back():
    mono = struct.pack("<3h", 1000, -2000, 32767)
    stereo = adapt_pcm_channels(mono, 1, 2)
    assert stereo == struct.pack("<6h", 1000, 1000, -2000, -2000, 32767, 32767)
    assert adapt_pcm_channels(stereo, 2, 1) == mono
    assert adapt_pcm_channels(stereo, 2, 2) == stereo


def test_adapt_pcm_channels_rejects_bad_inputs():
    with pytest.raises(InputValidationError):
        adapt_pcm_channels(b"\x00\x01\x02", 1, 2)
    with pytest.raises(InputValidationError):
        adapt_pcm_channels(b"\x00\x00", 3, 2)
    with pytest.raises(InputValidationError):
        adapt_pcm_channels(b"\x00\x00", 1, 2, sample_width=4)
    # R3-m02: floats like 2.0 must NOT pass integer channel/width validation.
    for bad in (1.0, 2.0, True, False):
        with pytest.raises(InputValidationError):
            adapt_pcm_channels(b"\x00\x00", bad, 2)  # type: ignore[arg-type]
        with pytest.raises(InputValidationError):
            adapt_pcm_channels(b"\x00\x00", 1, bad)  # type: ignore[arg-type]
        with pytest.raises(InputValidationError):
            adapt_pcm_channels(b"\x00\x00", 1, 2, sample_width=bad)  # type: ignore[arg-type]


def test_load_wav_pcm_converts_mono_validates_format_and_rejects_truncated(tmp_path):
    mono_samples = struct.pack("<4h", 10, 20, -30, 40)
    wav_ok = tmp_path / "ok_mono.wav"
    with wave.open(str(wav_ok), "wb") as wf:
        wf.setnchannels(1)
        wf.setsampwidth(2)
        wf.setframerate(16000)
        wf.writeframes(mono_samples)
    assert load_wav_pcm(wav_ok, target_rate=16000, target_channels=2) == struct.pack(
        "<8h", 10, 10, 20, 20, -30, -30, 40, 40
    )

    # Truncated WAV data (header claims 4 frames = 8 bytes, truncate last 2 bytes).
    wav_trunc = tmp_path / "trunc.wav"
    wav_trunc.write_bytes(wav_ok.read_bytes()[:-2])
    with pytest.raises(InputValidationError, match="truncated"):
        load_wav_pcm(wav_trunc, target_rate=16000, target_channels=2)

    wav_bad_rate = tmp_path / "bad_rate.wav"
    with wave.open(str(wav_bad_rate), "wb") as wf:
        wf.setnchannels(1)
        wf.setsampwidth(2)
        wf.setframerate(44100)
        wf.writeframes(mono_samples)
    with pytest.raises(InputValidationError, match="sample rate"):
        load_wav_pcm(wav_bad_rate, target_rate=16000, target_channels=2)

    wav_bad_width = tmp_path / "bad_width.wav"
    with wave.open(str(wav_bad_width), "wb") as wf:
        wf.setnchannels(1)
        wf.setsampwidth(1)
        wf.setframerate(16000)
        wf.writeframes(b"\x80\x80")
    with pytest.raises(InputValidationError, match="sample width"):
        load_wav_pcm(wav_bad_width, target_rate=16000, target_channels=2)


# --- Priority, Focus & Exclusivity (incl. B01/B02/M02/M03/M04) -------------- #
def test_preempt_interrupts_lower_priority_and_enforces_exclusivity():
    backend = _FakeBackend()
    gate = threading.Event()
    backend.next_write_gates.append(gate)

    with AudioSink(backend=backend) as sink:
        h_prompt = sink.play_pcm(
            struct.pack("<4h", 1, 2, 3, 4), channels=1, priority=AudioPriority.PROMPT
        )
        deadline = time.monotonic() + 2.0
        while not backend.sessions and time.monotonic() < deadline:
            time.sleep(0.005)
        assert backend.sessions[0].started.wait(timeout=2.0)

        h_emerg = sink.play_pcm(
            struct.pack("<2h", 99, 100),
            channels=1, priority=AudioPriority.EMERGENCY, policy=FocusPolicy.PREEMPT,
            wait=True, timeout=2.0,
        )
        assert h_prompt.wait(timeout=2.0)
        assert h_prompt.status == "preempted"
        assert h_emerg.status == "completed"
        assert backend.sessions[0].aborted is True
        assert backend.sessions[1].written == struct.pack("<4h", 99, 99, 100, 100)
        assert backend.max_concurrent == 1


def test_stream_close_retains_exclusivity_during_blocked_drain():
    """B01 regression: second stream cannot open until first stream's finish() completes."""
    backend = _FakeBackend()
    finish_gate = threading.Event()
    backend.next_finish_gates.append(finish_gate)

    with AudioSink(backend=backend) as sink:
        s1 = sink.open_stream(priority=AudioPriority.INTERCOM)
        close_done = threading.Event()

        def closer():
            s1.close()
            close_done.set()

        t_close = threading.Thread(target=closer)
        t_close.start()
        assert backend.sessions[0].finish_entered.wait(timeout=2.0)

        opened_s2 = []

        def opener():
            s2 = sink.open_stream(priority=AudioPriority.INTERCOM, policy=FocusPolicy.QUEUE, timeout=2.0)
            opened_s2.append(s2)
            s2.close()

        t_open = threading.Thread(target=opener)
        t_open.start()
        time.sleep(0.05)
        # While s1 is still draining, s2 must NOT have opened a second session.
        assert len(backend.sessions) == 1
        assert backend.max_concurrent == 1

        finish_gate.set()
        t_close.join(timeout=2.0)
        t_open.join(timeout=2.0)
        assert close_done.is_set()
        assert len(opened_s2) == 1
        assert backend.max_concurrent == 1


def test_stream_preempted_during_open_never_overlaps():
    """B02 regression: preempting a stream while open_playback() is blocked keeps max_concurrent == 1."""
    backend = _FakeBackend()
    open_entered = threading.Event()
    open_release = threading.Event()
    backend.next_open_gates.append((open_entered, open_release))

    with AudioSink(backend=backend) as sink:
        open_errors: list[BaseException] = []

        def open_low():
            try:
                sink.open_stream(priority=AudioPriority.PROMPT, policy=FocusPolicy.QUEUE)
            except BaseException as exc:  # noqa: BLE001
                open_errors.append(exc)

        t = threading.Thread(target=open_low)
        t.start()
        assert open_entered.wait(timeout=2.0)

        # Higher-priority PCM arrives while PROMPT stream is mid-open.
        h_high = sink.play_pcm(
            struct.pack("<2h", 77, 88),
            channels=1, priority=AudioPriority.INTERCOM, policy=FocusPolicy.PREEMPT,
        )
        time.sleep(0.05)
        # Second backend session MUST NOT start until first opener finishes aborting.
        assert len(backend.sessions) == 1

        open_release.set()
        t.join(timeout=2.0)
        assert h_high.wait(timeout=2.0)
        assert h_high.status == "completed"
        assert len(open_errors) == 1 and isinstance(open_errors[0], ResourceBusyError)
        assert backend.max_concurrent == 1


def test_waiting_prompt_stream_does_not_bypass_higher_priority_intercom_pcm():
    """M02 regression: unified arbiter runs INTERCOM PCM ahead of a waiting PROMPT stream."""
    backend = _FakeBackend()
    with AudioSink(backend=backend) as sink:
        s_emerg = sink.open_stream(priority=AudioPriority.EMERGENCY)

        def wait_prompt_stream():
            s_prompt = sink.open_stream(priority=AudioPriority.PROMPT, policy=FocusPolicy.QUEUE, timeout=3.0)
            s_prompt.write(struct.pack("<2h", 1, 2))
            s_prompt.close()

        t_prompt = threading.Thread(target=wait_prompt_stream)
        t_prompt.start()
        # Wait until the prompt stream has actually registered in _waiters.
        deadline = time.monotonic() + 2.0
        while len(sink._waiters) < 1 and time.monotonic() < deadline:
            time.sleep(0.005)
        assert len(sink._waiters) == 1

        h_intercom = sink.play_pcm(
            struct.pack("<2h", 55, 66),
            channels=1, priority=AudioPriority.INTERCOM, policy=FocusPolicy.PREEMPT,
            wait=True, timeout=3.0,
        )
        t_prompt.join(timeout=3.0)
        s_emerg.close()

        assert h_intercom.status == "completed"
        assert len(backend.sessions) == 3
        assert backend.sessions[0].aborted is True
        # Session 1 MUST be INTERCOM PCM; session 2 MUST be the waiting PROMPT stream.
        assert bytes(backend.sessions[1].written) == struct.pack("<4h", 55, 55, 66, 66)
        assert bytes(backend.sessions[2].written) == struct.pack("<4h", 1, 1, 2, 2)
        assert backend.max_concurrent == 1


def test_cancelled_queued_item_frees_capacity_immediately():
    """M03 regression: cancelling a queued item frees max_queue_size slot immediately."""
    backend = _FakeBackend()
    with AudioSink(backend=backend, max_queue_size=1) as sink:
        s = sink.open_stream(priority=AudioPriority.INTERCOM)
        try:
            h1 = sink.play_pcm(struct.pack("<2h", 1, 2), channels=1)
            assert h1.accepted is True
            assert h1.cancel() is True
            assert h1.status == "cancelled"

            h2 = sink.play_pcm(struct.pack("<2h", 3, 4), channels=1)
            assert h2.accepted is True
        finally:
            s.close()
        assert h2.wait(timeout=2.0)
        assert h2.status == "completed"


def test_stream_write_failure_releases_focus_for_next_playback():
    """M04 regression: backend write error aborts stream and frees focus immediately."""
    backend = _FakeBackend()
    backend.fail_next_write = True

    with AudioSink(backend=backend) as sink:
        stream = sink.open_stream(priority=AudioPriority.INTERCOM)
        with pytest.raises(RuntimeError, match="injected ALSA write error"):
            stream.write(struct.pack("<2h", 1, 2))
        assert stream.active is False

        # Focus must already be free without requiring stream.close().
        h = sink.play_pcm(struct.pack("<2h", 9, 10), channels=1, wait=True, timeout=2.0)
        assert h.status == "completed"
        stream.close()  # idempotent
        assert backend.max_concurrent == 1


def test_blocked_subprocess_write_aborts_within_bounded_timeout():
    """B03/M01 regression: abort() signals child first so blocked pipe writes unblock promptly."""
    session = AlsaSubprocessSession(
        [sys.executable, "-c", "import time; time.sleep(10)"],
        terminate_timeout=0.05,
        drain_timeout=0.2,
    )
    big_chunk = b"\x00" * (2 * 1024 * 1024)
    writer_done = threading.Event()

    def writer():
        try:
            session.write(big_chunk)
        except Exception:
            pass
        finally:
            writer_done.set()

    t = threading.Thread(target=writer, daemon=True)
    t.start()
    time.sleep(0.05)

    t0 = time.monotonic()
    session.abort()
    elapsed = time.monotonic() - t0
    assert writer_done.wait(timeout=1.0)
    assert session._proc.poll() is not None  # child reaped
    assert elapsed < 0.5, f"abort took too long ({elapsed:.3f}s)"


def test_graceful_stream_close_and_finish_do_not_deadlock_behind_stalled_write():
    """R2 B01 regression: AudioStream.close() and session.finish() escalate on stalled pipe write."""
    class _RealSubprocBackend(_FakeBackend):
        def open_playback(self, device, sample_rate, channels):
            return AlsaSubprocessSession(
                [sys.executable, "-c", "import time; time.sleep(10)"],
                terminate_timeout=0.05,
                drain_timeout=0.1,
            )

    # 1. Direct AlsaSubprocessSession.finish() during stalled write respects drain_timeout.
    sess = AlsaSubprocessSession(
        [sys.executable, "-c", "import time; time.sleep(10)"],
        terminate_timeout=0.05,
        drain_timeout=0.1,
    )
    w_done = threading.Event()
    threading.Thread(
        target=lambda: (sess.write(b"\x00" * (2 * 1024 * 1024)), w_done.set()),
        daemon=True,
    ).start()
    time.sleep(0.05)
    t0 = time.monotonic()
    with pytest.raises(TransportError, match="stalled write"):
        sess.finish()
    assert time.monotonic() - t0 < 0.6
    assert sess._proc.poll() is not None

    # 2. AudioStream.close(timeout=0.1) during stalled write escalates cleanly and frees focus.
    with AudioSink(backend=_RealSubprocBackend()) as sink:
        stream = sink.open_stream(priority=AudioPriority.INTERCOM)
        w2_done = threading.Event()

        def stalled_writer():
            try:
                stream.write(b"\x00" * (2 * 1024 * 1024))
            except Exception:
                pass
            finally:
                w2_done.set()

        threading.Thread(target=stalled_writer, daemon=True).start()
        time.sleep(0.05)
        t1 = time.monotonic()
        stream.close(timeout=0.1)
        assert time.monotonic() - t1 < 0.8
        assert w2_done.wait(timeout=1.0)
        assert sink.is_busy is False


def test_sink_close_synchronizes_with_opening_stream_and_never_re_enables_amp():
    """R2 M01 regression: AudioSink.close() waits for opening stream and keeps PA off."""
    backend = _FakeBackend()
    open_entered = threading.Event()
    open_release = threading.Event()
    backend.next_open_gates.append((open_entered, open_release))

    sink = AudioSink(backend=backend, idle_amp_off_sec=5.0)
    errors: list[BaseException] = []

    def opener():
        try:
            sink.open_stream(priority=AudioPriority.INTERCOM)
        except BaseException as exc:  # noqa: BLE001
            errors.append(exc)

    t = threading.Thread(target=opener)
    t.start()
    assert open_entered.wait(timeout=2.0)

    close_done = threading.Event()

    def closer():
        sink.close(timeout=2.0)
        close_done.set()

    tc = threading.Thread(target=closer)
    tc.start()
    time.sleep(0.05)
    # close() MUST wait until opening stream has aborted and released ownership.
    assert not close_done.is_set()
    open_release.set()
    tc.join(timeout=2.0)
    t.join(timeout=2.0)
    assert close_done.is_set()
    assert backend.active_count == 0
    assert sink.amp_enabled is False
    assert backend.amp_events[-1] is False


def test_failed_abort_latches_sink_faulted_and_blocks_overlapping_playback():
    """R2 M02 regression: if session.abort() fails, sink latches faulted instead of opening a second session."""
    class _UnkillableSession(_FakeSession):
        def abort(self) -> None:
            raise RuntimeError("cannot kill zombie process")

    class _FaultBackend(_FakeBackend):
        def open_playback(self, device, sample_rate, channels):
            with self.lock:
                self.active_count += 1
                self.max_concurrent = max(self.max_concurrent, self.active_count)
                sess = _UnkillableSession(self)
                self.sessions.append(sess)
                return sess

    backend = _FaultBackend()
    sink = AudioSink(backend=backend)
    try:
        s1 = sink.open_stream(priority=AudioPriority.PROMPT)
        # Preempting triggers failed abort -> sink becomes faulted, never opens a second session.
        h = sink.play_pcm(
            struct.pack("<2h", 1, 2), channels=1,
            priority=AudioPriority.INTERCOM, policy=FocusPolicy.PREEMPT,
        )
        assert h.wait(timeout=2.0)
        assert h.status == "failed"
        assert sink.faulted is True
        assert backend.max_concurrent == 1
        with pytest.raises(AdapterError) as caught:
            sink.open_stream(priority=AudioPriority.INTERCOM)
        assert caught.value.code == "sink_faulted"
    finally:
        sink.close(timeout=0.2)


def test_subprocess_finish_respects_drain_timeout_when_stderr_stays_open():
    """M01 regression: finish() enforces drain_timeout even if child stalls with stderr open."""
    session = AlsaSubprocessSession(
        [sys.executable, "-c", "import sys,time; sys.stderr.write('noise\\n'); sys.stderr.flush(); time.sleep(10)"],
        terminate_timeout=0.05,
        drain_timeout=0.15,
    )
    t0 = time.monotonic()
    with pytest.raises(TransportError, match="timed out"):
        session.finish()
    elapsed = time.monotonic() - t0
    assert elapsed < 1.0


def test_drop_if_busy_and_queue_timeout():
    backend = _FakeBackend()
    with AudioSink(backend=backend) as sink:
        s1 = sink.open_stream(priority=AudioPriority.INTERCOM)
        try:
            h_drop = sink.play_pcm(
                struct.pack("<2h", 30, 40), channels=1, policy=FocusPolicy.DROP_IF_BUSY
            )
            assert h_drop.accepted is False and h_drop.status == "dropped"
            with pytest.raises(ResourceBusyError):
                sink.open_stream(priority=AudioPriority.INTERCOM, policy=FocusPolicy.DROP_IF_BUSY)
            with pytest.raises(ResourceTimeoutError):
                sink.open_stream(priority=AudioPriority.PROMPT, policy=FocusPolicy.QUEUE, timeout=0.05)
        finally:
            s1.close()


# --- Mixer, Power Amplifier & idle auto-off (incl. M05, m05) ----------------- #
def test_mixer_volume_idle_amp_off_and_failure_backoff():
    clock = _FakeClock(start=1000.0)
    backend = _FakeBackend()
    backend.amp_off_failures_remaining = 1

    sink = AudioSink(backend=backend, idle_amp_off_sec=5.0, clock=clock)
    try:
        sink.set_volume(75)
        assert sink.get_volume() == 75
        for bad in (-1, 101, True, "50"):
            with pytest.raises(InputValidationError):
                sink.set_volume(bad)  # type: ignore[arg-type]

        h1 = sink.play_pcm(struct.pack("<2h", 5, 6), channels=1, wait=True, timeout=2.0)
        assert h1.status == "completed"
        assert backend.amp_events == [True]

        # Advance past idle window: first amp-off fails -> backs off (1.0s), must NOT tight-loop!
        clock.advance(6.0)
        deadline = time.monotonic() + 2.0
        while len(backend.amp_events) < 2 and time.monotonic() < deadline:
            time.sleep(0.01)
        time.sleep(0.08)
        assert backend.amp_events == [True, False]  # no tight retry spin during backoff!
        assert sink.amp_enabled is True

        # Advance past 1.0s failure backoff -> succeeds and marks amp_enabled=False.
        clock.advance(1.5)
        deadline = time.monotonic() + 2.0
        while sink.amp_enabled is not False and time.monotonic() < deadline:
            time.sleep(0.01)
        assert sink.amp_enabled is False
        assert backend.amp_events == [True, False, False]
    finally:
        sink.close()


def test_alsa_subprocess_backend_argv_and_asymmetric_volume_parsing(monkeypatch):
    seen_runs = []

    def fake_run(cmd, **kw):
        assert kw.get("shell") is False
        seen_runs.append(cmd)
        if "sget" in cmd:
            return SimpleNamespace(
                returncode=0,
                stdout=(
                    "Simple mixer control 'DAC Digital Volume',0\n"
                    "  Front Left: 153 [60%] [-20.00dB]\n"
                    "  Front Right: 204 [80%] [-12.75dB]\n"
                ),
                stderr="",
            )
        return SimpleNamespace(returncode=0, stdout="", stderr="")

    monkeypatch.setattr(S.subprocess, "run", fake_run)
    backend = AlsaSubprocessBackend()
    backend.set_volume(80)
    assert backend.get_volume() == 70  # average of 60% and 80%
    backend.set_amp_enabled(True)
    backend.set_amp_enabled(False)

    assert seen_runs == [
        ["amixer", "-c", "rockchiprv1126b", "sset", "DAC Digital Volume", "80%"],
        ["amixer", "-c", "rockchiprv1126b", "sget", "DAC Digital Volume"],
        ["amixer", "-c", "rockchiprv1126b", "sset", "Power Amplifier", "on"],
        ["amixer", "-c", "rockchiprv1126b", "sset", "Power Amplifier", "off"],
    ]

    # Mixed Playback + Capture lines must average ONLY Playback channels (ignore Capture 90%).
    monkeypatch.setattr(
        S.subprocess, "run",
        lambda *_a, **_kw: SimpleNamespace(
            returncode=0,
            stdout=(
                "Simple mixer control 'Master',0\n"
                "  Front Left: Playback 26 [10%] Capture 230 [90%]\n"
                "  Front Right: Playback 51 [20%]\n"
                "  Capture Left: Capture 230 [90%]\n"
            ),
            stderr="",
        ),
    )
    # Line 1 has both Playback/Capture; verify clean playback-only control output:
    monkeypatch.setattr(
        S.subprocess, "run",
        lambda *_a, **_kw: SimpleNamespace(
            returncode=0,
            stdout=(
                "Simple mixer control 'DAC',0\n"
                "  Front Left: Playback 26 [10%] [-40.00dB]\n"
                "  Front Right: Playback 51 [20%] [-30.00dB]\n"
                "  Capture Left: Capture 230 [90%] [0.00dB]\n"
            ),
            stderr="",
        ),
    )
    assert backend.get_volume() == 15

    # Out-of-range percentage & non-zero exit both raise DeviceControlError.
    monkeypatch.setattr(
        S.subprocess, "run",
        lambda *_a, **_kw: SimpleNamespace(returncode=0, stdout="Mono: 300 [150%]\n", stderr=""),
    )
    with pytest.raises(DeviceControlError):
        backend.get_volume()

    monkeypatch.setattr(
        S.subprocess, "run",
        lambda *_a, **_kw: SimpleNamespace(returncode=1, stdout="", stderr="No such control"),
    )
    with pytest.raises(DeviceControlError):
        backend.set_volume(50)


def test_backend_error_recovers_and_close_cancels_queued():
    backend = _FakeBackend()
    backend.fail_next_open = True

    with AudioSink(backend=backend) as sink:
        h_fail = sink.play_pcm(struct.pack("<2h", 1, 2), channels=1, wait=True, timeout=2.0)
        assert h_fail.status == "failed" and isinstance(h_fail.error, RuntimeError)

        h_ok = sink.play_pcm(struct.pack("<2h", 3, 4), channels=1, wait=True, timeout=2.0)
        assert h_ok.status == "completed"

        gate = threading.Event()
        backend.next_write_gates.append(gate)
        h_active = sink.play_pcm(struct.pack("<2h", 5, 6), channels=1)
        deadline = time.monotonic() + 2.0
        while len(backend.sessions) < 2 and time.monotonic() < deadline:
            time.sleep(0.005)
        assert backend.sessions[1].started.wait(timeout=2.0)
        h_queued = sink.play_pcm(struct.pack("<2h", 7, 8), channels=1)

    assert h_active.wait(timeout=2.0) and h_active.status == "cancelled"
    assert h_queued.wait(timeout=2.0) and h_queued.status == "cancelled"
    assert not sink._worker.is_alive()

    with pytest.raises(AdapterError) as caught:
        sink.play_pcm(struct.pack("<2h", 9, 10), channels=1)
    assert caught.value.code == "sink_closed"


def test_timed_out_sink_close_still_disables_amp_when_opening_finishes():
    """R3-M01 regression: first close(timeout=...) timing out does not leave PA permanently enabled."""
    backend = _FakeBackend()
    open_entered = threading.Event()
    open_release = threading.Event()
    backend.next_open_gates.append((open_entered, open_release))

    sink = AudioSink(backend=backend, idle_amp_off_sec=5.0)
    errors: list[BaseException] = []

    def opener():
        try:
            sink.open_stream(priority=AudioPriority.INTERCOM)
        except BaseException as exc:  # noqa: BLE001
            errors.append(exc)

    t = threading.Thread(target=opener)
    t.start()
    assert open_entered.wait(timeout=2.0)

    with pytest.raises(ResourceTimeoutError):
        sink.close(timeout=0.02)

    open_release.set()
    t.join(timeout=2.0)
    # Subsequent close() resumes cleanup cleanly (and opener itself also triggers amp-off).
    sink.close(timeout=2.0)
    assert backend.active_count == 0
    assert sink.amp_enabled is False
    assert backend.amp_events[-1] is False

    # R4 M01 regression: queued play_pcm() whose open outlives close(timeout=...) ALSO disables PA on exit.
    backend2 = _FakeBackend()
    open_entered2 = threading.Event()
    open_release2 = threading.Event()
    backend2.next_open_gates.append((open_entered2, open_release2))
    sink2 = AudioSink(backend=backend2, idle_amp_off_sec=5.0)
    h = sink2.play_pcm(struct.pack("<2h", 1, 2), channels=1)
    assert open_entered2.wait(timeout=2.0)
    with pytest.raises(ResourceTimeoutError):
        sink2.close(timeout=0.02)
    open_release2.set()
    assert h.wait(timeout=2.0)
    deadline = time.monotonic() + 2.0
    while sink2.amp_enabled is not False and time.monotonic() < deadline:
        time.sleep(0.01)
    assert sink2.amp_enabled is False
    assert backend2.amp_events == [True, False]

    # R4 m01: AudioSink.close() rejects non-finite/negative/bool timeouts.
    for bad_t in (-1.0, float("nan"), float("inf"), True):
        with pytest.raises(InputValidationError):
            sink2.close(timeout=bad_t)  # type: ignore[arg-type]


def test_concurrent_subprocess_abort_and_finish_waits_for_termination():
    """R3-M02 regression: finish() concurrent with abort() waits until child actually terminates."""
    sess = AlsaSubprocessSession(
        [sys.executable, "-c", "import time; time.sleep(10)"],
        terminate_timeout=0.05,
        drain_timeout=0.5,
    )
    # Simulate abort() having set _closed=True before termination completes.
    sess._closed = True
    sess._aborted = True

    finish_done = threading.Event()
    finish_err: list[BaseException] = []

    def caller_finish():
        try:
            sess.finish()
        except BaseException as exc:  # noqa: BLE001
            finish_err.append(exc)
        finally:
            finish_done.set()

    tf = threading.Thread(target=caller_finish)
    tf.start()
    time.sleep(0.05)
    # finish() MUST still be waiting because termination is not yet confirmed!
    assert not finish_done.is_set()
    sess.abort()
    tf.join(timeout=2.0)
    assert finish_done.is_set() and finish_err == []
    assert sess._proc.poll() is not None


def test_subprocess_stderr_thread_start_failure_reaps_child(monkeypatch):
    """R3-M06 regression: Thread.start() failure after Popen terminates and reaps child."""
    created_procs = []
    orig_popen = S.subprocess.Popen

    def tracking_popen(*a, **kw):
        p = orig_popen(*a, **kw)
        created_procs.append(p)
        return p

    monkeypatch.setattr(S.subprocess, "Popen", tracking_popen)
    monkeypatch.setattr(S.threading.Thread, "start", lambda self: (_ for _ in ()).throw(RuntimeError("no threads")))

    with pytest.raises(RuntimeError, match="no threads"):
        AlsaSubprocessSession([sys.executable, "-c", "import time; time.sleep(10)"])

    assert len(created_procs) == 1
    assert created_procs[0].poll() is not None  # child terminated and reaped!


def test_constructor_validation():
    for bad in (
        {"device": ""},
        {"device": "-Dbad"},
        {"sample_rate": 0},
        {"channels": 4},
        {"channels": 2.0},
        {"idle_amp_off_sec": 0},
        {"idle_amp_off_sec": float("inf")},
        {"max_queue_size": 0},
    ):
        with pytest.raises(ConfigurationError):
            AudioSink(backend=_FakeBackend(), **bad)
