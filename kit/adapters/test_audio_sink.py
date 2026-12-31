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


    # R9-M03: transient abort failure with auto_amp=True does not mark shutdown complete;
    # a subsequent close() retries abort, releases faulted owner, and disables PA.
    class _TransientAbortSession(_FakeSession):
        def __init__(self, backend):
            super().__init__(backend)
            self.abort_attempts = 0

        def abort(self) -> None:
            self.abort_attempts += 1
            if self.abort_attempts == 1:
                raise RuntimeError("transient abort failure")
            super().abort()

    class _TransientFaultBackend(_FakeBackend):
        def open_playback(self, device, sample_rate, channels):
            with self.lock:
                self.active_count += 1
                self.max_concurrent = max(self.max_concurrent, self.active_count)
                sess = _TransientAbortSession(self)
                self.sessions.append(sess)
                return sess

    t_backend = _TransientFaultBackend()
    t_sink = AudioSink(backend=t_backend, auto_amp=True)
    t_sink.open_stream(priority=AudioPriority.PROMPT)
    assert t_backend.amp_events == [True]
    t_sink.close(timeout=0.5)  # 1st close: abort fails -> faulted owner retained, shutdown NOT complete
    assert t_sink.faulted is True
    assert t_sink._shutdown_complete is False
    assert t_backend.amp_events == [True]
    t_sink.close(timeout=0.5)  # 2nd close: retry abort succeeds -> releases owner & turns PA Off
    assert t_backend.sessions[0].abort_attempts == 2
    assert t_backend.amp_events == [True, False]
    assert t_sink.amp_enabled is False
    assert t_sink._shutdown_complete is True

    # R10-M02: transient abort failure with auto_amp=False (no managed PA cleanup) MUST ALSO
    # leave _shutdown_complete=False so a subsequent close() can retry abort and release the session.
    m_backend = _TransientFaultBackend()
    m_sink = AudioSink(backend=m_backend, auto_amp=False)
    m_sink.open_stream(priority=AudioPriority.PROMPT)
    m_sink.close(timeout=0.5)
    assert m_sink.faulted is True
    assert m_sink._shutdown_complete is False
    assert m_backend.active_count == 1
    m_sink.close(timeout=0.5)
    assert m_backend.sessions[0].abort_attempts == 2
    assert m_backend.active_count == 0
    assert m_sink._shutdown_complete is True

    # R10-M01: interrupted open_stream() and play_pcm() preserve owner.session across a transient
    # abort failure so repeated close() performs a real 2nd abort before releasing owner & disabling PA.
    for mode in ("stream", "pcm"):
        open_entered = threading.Event()
        open_release = threading.Event()

        class _GatedTransientBackend(_FakeBackend):
            def __init__(self) -> None:
                super().__init__()
                self.active_count_at_amp_off: list[int] = []

            def open_playback(self, device, sample_rate, channels):
                with self.lock:
                    self.active_count += 1
                    self.max_concurrent = max(self.max_concurrent, self.active_count)
                    sess = _TransientAbortSession(self)
                    self.sessions.append(sess)
                open_entered.set()
                assert open_release.wait(timeout=2.0)
                return sess

            def set_amp_enabled(self, enabled: bool) -> None:
                if not enabled:
                    with self.lock:
                        self.active_count_at_amp_off.append(self.active_count)
                super().set_amp_enabled(enabled)

        g_backend = _GatedTransientBackend()
        g_sink = AudioSink(backend=g_backend, auto_amp=True)
        if mode == "stream":
            t_op = threading.Thread(
                target=lambda: _swallow_exc(lambda: g_sink.open_stream(priority=AudioPriority.INTERCOM))
            )
            t_op.start()
        else:
            h_pcm = g_sink.play_pcm(struct.pack("<2h", 1, 2), channels=1)
        assert open_entered.wait(timeout=2.0)

        with pytest.raises(ResourceTimeoutError):
            g_sink.close(timeout=0.02)
        open_release.set()
        if mode == "stream":
            t_op.join(timeout=2.0)
            assert not t_op.is_alive()
        else:
            assert h_pcm.wait(timeout=2.0)
        assert g_sink.faulted is True
        assert g_backend.sessions[0].abort_attempts == 1
        assert g_backend.active_count == 1
        assert g_backend.amp_events == [True]

        # Retry close() performs the real 2nd abort, releases ownership, and disables PA.
        g_sink.close(timeout=2.0)
        assert g_backend.sessions[0].abort_attempts == 2
        assert g_backend.active_count == 0
        assert g_backend.amp_events == [True, False]
        assert g_backend.active_count_at_amp_off == [0]
        assert g_sink._shutdown_complete is True


def _swallow_exc(fn):
    try:
        fn()
    except Exception:
        pass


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
        # D4(a): cached PA state is invalidated on stream close (never stale True).
        assert sink.amp_enabled is None

        # Advance past idle window: first amp-off fails -> backs off (1.0s), must NOT tight-loop!
        clock.advance(6.0)
        deadline = time.monotonic() + 2.0
        while len(backend.amp_events) < 2 and time.monotonic() < deadline:
            time.sleep(0.01)
        time.sleep(0.08)
        assert backend.amp_events == [True, False]  # no tight retry spin during backoff!
        assert sink.amp_enabled is None

        # Advance past 1.0s failure backoff -> succeeds and marks amp_enabled=False.
        clock.advance(1.5)
        deadline = time.monotonic() + 2.0
        while sink.amp_enabled is not False and time.monotonic() < deadline:
            time.sleep(0.01)
        assert sink.amp_enabled is False
        assert backend.amp_events == [True, False, False]
    finally:
        sink.close()


def test_d4a_rk_dsm_auto_resets_pa_on_stream_close_and_reasserts_on_next_play():
    """D4(a) regression: snd_soc_rk_dsm resets PA to Off on PCM close."""
    class _RkDsmBackend(_FakeBackend):
        def __init__(self) -> None:
            super().__init__()
            self.hw_amp = False
            self.get_amp_calls = 0

        def _on_session_end(self, sess: _FakeSession) -> None:
            super()._on_session_end(sess)
            with self.lock:
                self.hw_amp = False  # kernel driver resets PA when aplay closes PCM

        def set_amp_enabled(self, enabled: bool) -> None:
            super().set_amp_enabled(enabled)
            with self.lock:
                self.hw_amp = enabled

        def get_amp_enabled(self) -> bool:
            with self.lock:
                self.get_amp_calls += 1
                return self.hw_amp

    clock = _FakeClock(start=500.0)
    backend = _RkDsmBackend()
    with AudioSink(backend=backend, idle_amp_off_sec=5.0, clock=clock) as sink:
        # 1. First playback turns PA on; kernel resets PA to Off on stream close.
        h1 = sink.play_pcm(struct.pack("<2h", 1, 2), channels=1, wait=True, timeout=2.0)
        assert h1.status == "completed"
        assert backend.amp_events == [True]
        assert sink.amp_enabled is None  # not stale True
        assert sink.get_amp_enabled() is False  # live hardware query
        assert sink.amp_enabled is False

        # 2. Second playback MUST re-assert PA On (never skip due to stale cache).
        h2 = sink.play_pcm(struct.pack("<2h", 3, 4), channels=1, wait=True, timeout=2.0)
        assert h2.status == "completed"
        assert backend.amp_events == [True, True]
        assert sink.amp_enabled is None

        # 3. Idle sweep issues idempotent set_amp_enabled(False) after inactivity and confirms amp Off.
        clock.advance(6.0)
        deadline = time.monotonic() + 2.0
        while sink.amp_enabled is not False and time.monotonic() < deadline:
            time.sleep(0.01)
        assert sink.amp_enabled is False
        assert backend.amp_events == [True, True, False]

        # 4. Manual set_amp_enabled(True) without a stream DOES get turned off after idle.
        sink.set_amp_enabled(True)
        assert sink.amp_enabled is True
        assert backend.hw_amp is True
        clock.advance(6.0)
        deadline = time.monotonic() + 2.0
        while sink.amp_enabled is not False and time.monotonic() < deadline:
            time.sleep(0.01)
        assert sink.amp_enabled is False
        assert backend.hw_amp is False
        assert backend.amp_events == [True, True, False, True, False]


def test_m01_concurrent_get_and_set_amp_cannot_publish_stale_cache_after_pcm_close():
    """M01 & R2-M01/m01 regression: in-flight get/set amp cannot leave stale True or stale False."""
    class _RacyBackend(_FakeBackend):
        def __init__(self) -> None:
            super().__init__()
            self.hw_amp = False
            self.read_entered = threading.Event()
            self.read_release = threading.Event()
            self.write_entered = threading.Event()
            self.write_release = threading.Event()
            self.gate_next_read = False
            self.gate_next_write_mode: str | None = None  # "after" | "before"
            self.gate_timed_out = False

        def _on_session_end(self, sess: _FakeSession) -> None:
            super()._on_session_end(sess)
            with self.lock:
                self.hw_amp = False

        def set_amp_enabled(self, enabled: bool) -> None:
            with self.lock:
                mode = self.gate_next_write_mode if enabled else None
                if mode is not None:
                    self.gate_next_write_mode = None
            if mode == "before":
                self.write_entered.set()
                if not self.write_release.wait(timeout=2.0):
                    self.gate_timed_out = True
            super().set_amp_enabled(enabled)
            with self.lock:
                self.hw_amp = enabled
            if mode == "after":
                self.write_entered.set()
                if not self.write_release.wait(timeout=2.0):
                    self.gate_timed_out = True

        def get_amp_enabled(self) -> bool:
            with self.lock:
                sampled = self.hw_amp
                should_gate = self.gate_next_read
                if should_gate:
                    self.gate_next_read = False
            if should_gate:
                self.read_entered.set()
                if not self.read_release.wait(timeout=2.0):
                    self.gate_timed_out = True
            return sampled

    # 1. get_amp_enabled() samples True while stream is open, pauses while stream closes -> must NOT publish True.
    backend = _RacyBackend()
    with AudioSink(backend=backend, auto_amp=True) as sink:
        stream = sink.open_stream(priority=AudioPriority.INTERCOM)
        assert backend.hw_amp is True
        backend.gate_next_read = True
        results: list[bool | None] = []
        t_read = threading.Thread(target=lambda: results.append(sink.get_amp_enabled()))
        t_read.start()
        assert backend.read_entered.wait(timeout=2.0)

        stream.close()
        assert backend.hw_amp is False
        assert sink.amp_enabled is None

        backend.read_release.set()
        t_read.join(timeout=2.0)
        assert not t_read.is_alive()
        assert backend.gate_timed_out is False
        assert results == [None]
        assert sink.amp_enabled is None  # stale True was rejected

    # 2. set_amp_enabled(True) writes before stream closes, pauses before publish -> must NOT publish stale True.
    backend2 = _RacyBackend()
    with AudioSink(backend=backend2, auto_amp=True) as sink2:
        stream2 = sink2.open_stream(priority=AudioPriority.INTERCOM)
        backend2.gate_next_write_mode = "after"
        t_write = threading.Thread(target=lambda: sink2.set_amp_enabled(True))
        t_write.start()
        assert backend2.write_entered.wait(timeout=2.0)

        stream2.close()
        assert backend2.hw_amp is False

        backend2.write_release.set()
        t_write.join(timeout=2.0)
        assert not t_write.is_alive()
        assert backend2.gate_timed_out is False
        assert sink2.amp_enabled is None  # stale True rejected

    # 3. Reverse order (R2-M01): PA starts False during active stream; set_amp_enabled(True) pauses BEFORE
    #    hardware write while stream closes, then applies True -> cache must be None (not stale False) and live is True.
    backend3 = _RacyBackend()
    with AudioSink(backend=backend3, auto_amp=True) as sink3:
        stream3 = sink3.open_stream(priority=AudioPriority.INTERCOM)
        sink3.set_amp_enabled(False)
        assert sink3.amp_enabled is False
        assert backend3.hw_amp is False

        backend3.gate_next_write_mode = "before"
        t_write3 = threading.Thread(target=lambda: sink3.set_amp_enabled(True))
        t_write3.start()
        assert backend3.write_entered.wait(timeout=2.0)

        stream3.close()
        assert backend3.hw_amp is False

        backend3.write_release.set()
        t_write3.join(timeout=2.0)
        assert not t_write3.is_alive()
        assert backend3.gate_timed_out is False
        assert backend3.hw_amp is True
        assert sink3.amp_enabled is None  # must NOT retain stale False!
        assert sink3.get_amp_enabled() is True
        assert sink3.amp_enabled is True


def test_m02_failed_live_pa_query_falls_back_to_explicit_amp_off_and_retryable_close():
    """M02 regression: failing get_amp_enabled() must not block shutdown or idle amp-off."""
    class _FailingQueryBackend(_FakeBackend):
        def __init__(self, query_exc: Exception) -> None:
            super().__init__()
            self.query_exc = query_exc

        def get_amp_enabled(self) -> bool:
            raise self.query_exc

    # 1. Shutdown succeeds via explicit set_amp_enabled(False) even if get_amp_enabled() raises.
    for exc in (
        DeviceControlError("sget malformed", operation="audio_sink.get_amp"),
        TransportError("sget timeout", operation="audio_sink.get_amp"),
    ):
        backend = _FailingQueryBackend(exc)
        sink = AudioSink(backend=backend, auto_amp=True)
        sink.set_amp_enabled(True)
        sink.close()
        assert backend.amp_events == [True, False]
        assert sink.amp_enabled is False

    # 2. Idle sweep still disables PA despite persistent get_amp_enabled() failures.
    clock = _FakeClock(start=200.0)
    backend_idle = _FailingQueryBackend(TransportError("sget timeout", operation="audio_sink.get_amp"))
    with AudioSink(backend=backend_idle, idle_amp_off_sec=5.0, clock=clock) as sink_idle:
        sink_idle.set_amp_enabled(True)
        clock.advance(6.0)
        deadline = time.monotonic() + 2.0
        while sink_idle.amp_enabled is not False and time.monotonic() < deadline:
            time.sleep(0.01)
        assert sink_idle.amp_enabled is False
        assert backend_idle.amp_events == [True, False]

    # 3. Both get_amp_enabled() and set_amp_enabled(False) fail on first close(); retry close() succeeds.
    backend_retry = _FailingQueryBackend(TransportError("sget timeout", operation="audio_sink.get_amp"))
    backend_retry.amp_off_failures_remaining = 1
    sink_retry = AudioSink(backend=backend_retry, auto_amp=True)
    sink_retry.set_amp_enabled(True)
    sink_retry.close()  # first close fails amp-off, so shutdown stays retryable
    assert backend_retry.amp_events == [True, False]
    assert sink_retry.amp_enabled is True
    sink_retry.close()  # second close retries and completes cleanup
    assert backend_retry.amp_events == [True, False, False]
    assert sink_retry.amp_enabled is False


def test_m03_set_amp_enabled_true_rejected_during_and_after_shutdown():
    """M03 regression: public set_amp_enabled(True) cannot leave PA on during/after close()."""
    # 1. After close(), set_amp_enabled(True) raises sink_closed; set_amp_enabled(False) remains allowed.
    backend = _FakeBackend()
    sink = AudioSink(backend=backend, auto_amp=True)
    sink.close()
    with pytest.raises(AdapterError) as caught:
        sink.set_amp_enabled(True)
    assert caught.value.code == "sink_closed"
    assert backend.amp_events == []
    sink.set_amp_enabled(False)
    assert backend.amp_events == [False]

    # 2. Setter in progress when close() starts is followed by confirmed shutdown amp-off.
    class _GatedEnableBackend(_FakeBackend):
        def __init__(self) -> None:
            super().__init__()
            self.entered = threading.Event()
            self.release = threading.Event()

        def set_amp_enabled(self, enabled: bool) -> None:
            super().set_amp_enabled(enabled)
            if enabled:
                self.entered.set()
                self.release.wait(timeout=3.0)

    backend2 = _GatedEnableBackend()
    sink2 = AudioSink(backend=backend2, auto_amp=True)
    t_set = threading.Thread(target=lambda: sink2.set_amp_enabled(True))
    t_set.start()
    assert backend2.entered.wait(timeout=2.0)

    t_close = threading.Thread(target=sink2.close)
    t_close.start()
    # Wait deterministically until close() has flipped _closed and stopped the worker.
    deadline = time.monotonic() + 2.0
    while (not sink2._closed or sink2._worker.is_alive()) and time.monotonic() < deadline:
        time.sleep(0.005)
    assert sink2._closed is True and not sink2._worker.is_alive()

    # Queued setter behind shutdown MUST be rejected once close() flips _closed.
    queued_entered = threading.Event()
    queued_err: list[BaseException] = []

    def queued_setter():
        queued_entered.set()
        try:
            sink2.set_amp_enabled(True)
        except BaseException as exc:  # noqa: BLE001
            queued_err.append(exc)

    t_queued = threading.Thread(target=queued_setter)
    t_queued.start()
    assert queued_entered.wait(timeout=2.0)

    backend2.release.set()
    t_set.join(timeout=2.0)
    t_close.join(timeout=2.0)
    t_queued.join(timeout=2.0)
    assert not t_set.is_alive() and not t_close.is_alive() and not t_queued.is_alive()

    assert len(queued_err) == 1 and isinstance(queued_err[0], AdapterError)
    assert queued_err[0].code == "sink_closed"
    assert backend2.amp_events == [True, False]
    assert sink2.amp_enabled is False


def test_r4_m02_timed_out_close_disables_pa_after_concurrent_preemption_finishes():
    """R4-M02 regression: _finish_preempt_unlocked triggers shutdown PA cleanup after owner release."""
    abort_entered = threading.Event()
    abort_release = threading.Event()

    class _GatedAbortSession(_FakeSession):
        def __init__(self, backend):
            super().__init__(backend)
            self._gated_once = False
            self._gate_lock = threading.Lock()

        def abort(self) -> None:
            with self._gate_lock:
                should_gate = not self._gated_once
                self._gated_once = True
            if should_gate:
                abort_entered.set()
                assert abort_release.wait(timeout=2.0)
            super().abort()

    class _GatedAbortBackend(_FakeBackend):
        def open_playback(self, device, sample_rate, channels):
            with self.lock:
                self.active_count += 1
                self.max_concurrent = max(self.max_concurrent, self.active_count)
                sess = _GatedAbortSession(self)
                self.sessions.append(sess)
                return sess

    backend = _GatedAbortBackend()
    sink = AudioSink(backend=backend, auto_amp=True)
    sink.open_stream(priority=AudioPriority.PROMPT)
    assert backend.amp_events == [True]

    t_preempt = threading.Thread(
        target=lambda: sink.play_pcm(
            struct.pack("<2h", 1, 2), channels=1,
            priority=AudioPriority.INTERCOM, policy=FocusPolicy.PREEMPT,
        )
    )
    t_preempt.start()
    assert abort_entered.wait(timeout=2.0)

    # close(timeout=0) marks sink closed and times out while preemption abort is in flight.
    with pytest.raises(ResourceTimeoutError):
        sink.close(timeout=0)

    abort_release.set()
    t_preempt.join(timeout=2.0)
    assert not t_preempt.is_alive()
    # Preempt finalization MUST turn PA off without requiring a second close() call.
    assert backend.amp_events == [True, False]
    assert sink.amp_enabled is False


def test_r4_m03_ambiguous_pa_enable_failure_still_reconciles_on_shutdown():
    """R4-M03 regression: ambiguous TransportError after hardware PA flip still disables PA on close()."""
    class _AmbiguousEnableBackend(_FakeBackend):
        def __init__(self) -> None:
            super().__init__()
            self.hw_amp = False
            self.fail_next_enable = True

        def set_amp_enabled(self, enabled: bool) -> None:
            super().set_amp_enabled(enabled)
            with self.lock:
                self.hw_amp = enabled
                if enabled and self.fail_next_enable:
                    self.fail_next_enable = False
                    raise TransportError("amixer timed out after flipping PA", operation="audio_sink.set_amp")

        def get_amp_enabled(self) -> bool:
            with self.lock:
                return self.hw_amp

    # 1. Manual set_amp_enabled(True) fails ambiguously after enabling hardware PA -> close() disables PA.
    b1 = _AmbiguousEnableBackend()
    sink1 = AudioSink(backend=b1, auto_amp=True)
    with pytest.raises(TransportError):
        sink1.set_amp_enabled(True)
    assert b1.hw_amp is True
    assert sink1.amp_enabled is None
    sink1.close()
    assert b1.hw_amp is False
    assert b1.amp_events == [True, False]
    assert sink1.amp_enabled is False

    # 2. Automatic open_stream() enable fails ambiguously after enabling hardware PA -> close() disables PA.
    b2 = _AmbiguousEnableBackend()
    sink2 = AudioSink(backend=b2, auto_amp=True)
    with pytest.raises(TransportError):
        sink2.open_stream(priority=AudioPriority.INTERCOM)
    assert b2.hw_amp is True
    assert sink2.amp_enabled is None
    sink2.close()
    assert b2.hw_amp is False
    assert b2.amp_events == [True, False]
    assert sink2.amp_enabled is False


def test_r5_m01_idle_amp_off_serialized_with_manual_mode_stream_open():
    """R5-M01 regression: idle PA sweep cannot disable PA after an auto_amp=False stream opens."""
    # 1. Idle worker blocked in set_amp_enabled(False) completes BEFORE open_playback() runs.
    off_entered = threading.Event()
    off_release = threading.Event()

    class _GatedIdleOffBackend(_FakeBackend):
        def __init__(self) -> None:
            super().__init__()
            self.hw_amp = False
            self.timeline: list[str] = []

        def open_playback(self, device: str, sample_rate: int, channels: int) -> PlaybackSession:
            with self.lock:
                self.timeline.append("open_playback")
            return super().open_playback(device, sample_rate, channels)

        def set_amp_enabled(self, enabled: bool) -> None:
            super().set_amp_enabled(enabled)
            if not enabled:
                off_entered.set()
                assert off_release.wait(timeout=2.0)
            with self.lock:
                self.hw_amp = enabled
                self.timeline.append(f"amp:{enabled}")

        def get_amp_enabled(self) -> bool:
            with self.lock:
                return self.hw_amp

    clock = _FakeClock(start=100.0)
    b1 = _GatedIdleOffBackend()
    with AudioSink(backend=b1, auto_amp=False, idle_amp_off_sec=5.0, clock=clock) as sink1:
        sink1.set_amp_enabled(True)
        clock.advance(6.0)
        assert off_entered.wait(timeout=2.0)

        opened: list[object] = []

        def open_s():
            s = sink1.open_stream(priority=AudioPriority.INTERCOM)
            opened.append(s)

        t_open = threading.Thread(target=open_s)
        t_open.start()
        # Wait until open_stream() has claimed ownership and is blocked behind _mixer_lock.
        deadline = time.monotonic() + 2.0
        while not sink1.is_busy and time.monotonic() < deadline:
            time.sleep(0.005)
        assert sink1.is_busy is True
        assert b1.active_count == 0  # MUST NOT open playback while amp-off is in flight!

        off_release.set()
        t_open.join(timeout=2.0)
        assert not t_open.is_alive() and len(opened) == 1
        # Amp-off finished strictly before playback opened (never disabled mid-stream).
        assert b1.timeline == ["amp:True", "amp:False", "open_playback"]
        opened[0].close()  # type: ignore[union-attr]

    # R9-M01: public get_amp_enabled() returning False never cancels managed idle or shutdown PA cleanup.
    class _FalseReadingBackend(_FakeBackend):
        def get_amp_enabled(self) -> bool:
            return False

    b_shut = _FalseReadingBackend()
    s_shut = AudioSink(backend=b_shut, auto_amp=True)
    s_shut.set_amp_enabled(True)
    assert s_shut.get_amp_enabled() is False
    s_shut.close()
    assert b_shut.amp_events == [True, False]

    clk_idle = _FakeClock(start=400.0)
    b_idle = _FalseReadingBackend()
    with AudioSink(backend=b_idle, idle_amp_off_sec=5.0, clock=clk_idle) as s_idle:
        s_idle.set_amp_enabled(True)
        assert s_idle.get_amp_enabled() is False
        clk_idle.advance(6.0)
        deadline = time.monotonic() + 2.0
        while len(b_idle.amp_events) < 2 and time.monotonic() < deadline:
            time.sleep(0.01)
        assert b_idle.amp_events == [True, False]


def test_alsa_subprocess_backend_d1_d2_d4_hardware_formats(monkeypatch):
    """D1/D2/D4(b)/M04/M05/m01 regression against real V1.3.4 amixer controls & outputs."""
    seen_runs: list[list[str]] = []
    hw_raw = {"val": 255}
    hw_limits = {"lo": 0, "hi": 510}
    hw_amp = {"val": "Off"}

    def fake_run(cmd, **kw):
        assert kw.get("shell") is False
        seen_runs.append(cmd)
        op, ctrl = cmd[3], cmd[4]
        if ctrl == "DAC Digital" and op == "sset":
            # Realistic ALSA mixer clamps written raw value to physical limits.
            requested = int(cmd[5])
            hw_raw["val"] = max(hw_limits["lo"], min(hw_limits["hi"], requested))
            return SimpleNamespace(returncode=0, stdout="", stderr="")
        if ctrl == "DAC Digital" and op == "sget":
            raw = hw_raw["val"]
            hi = hw_limits["hi"]
            pct = int(round(raw * 100 / hi)) if hi else 0
            db = "0.00dB" if raw == 255 else ("191.25dB" if raw > 255 else "-10.00dB")
            return SimpleNamespace(
                returncode=0,
                stdout=(
                    "Simple mixer control 'DAC Digital',0\n"
                    "  Capabilities: volume\n"
                    "  Playback channels: Front Left - Front Right\n"
                    "  Capture channels: Front Left - Front Right\n"
                    f"  Limits: {hw_limits['lo']} - {hi}\n"
                    f"  Front Left: {raw} [{pct}%] [{db}]\n"
                    f"  Front Right: {raw} [{pct}%] [{db}]\n"
                ),
                stderr="",
            )
        if ctrl == "Power Amplifier" and op == "sset":
            if cmd[5] not in ("On", "Off"):
                return SimpleNamespace(returncode=1, stdout="", stderr="amixer: Invalid command!\n")
            hw_amp["val"] = cmd[5]
            return SimpleNamespace(returncode=0, stdout="", stderr="")
        if ctrl == "Power Amplifier" and op == "sget":
            return SimpleNamespace(
                returncode=0,
                stdout=(
                    "Simple mixer control 'Power Amplifier',0\n"
                    "  Capabilities: enum\n"
                    "  Items: 'Off' 'On'\n"
                    f"  Item0: '{hw_amp['val']}'\n"
                ),
                stderr="",
            )
        return SimpleNamespace(returncode=1, stdout="", stderr="Unable to find simple control")

    monkeypatch.setattr(S.subprocess, "run", fake_run)
    backend = AlsaSubprocessBackend()
    assert backend.volume_control == "DAC Digital"
    assert backend.volume_max_raw == 255

    # D4(b): initial hardware 255 [50%] [0.00dB] maps cleanly to 100% linear ceiling.
    assert backend.get_volume() == 100
    backend.set_volume(80)
    assert hw_raw["val"] == 204
    assert backend.get_volume() == 80
    backend.set_amp_enabled(True)
    assert backend.get_amp_enabled() is True
    backend.set_amp_enabled(False)
    assert backend.get_amp_enabled() is False

    assert seen_runs == [
        ["amixer", "-c", "rockchiprv1126b", "sget", "DAC Digital"],
        ["amixer", "-c", "rockchiprv1126b", "sset", "DAC Digital", "204"],
        ["amixer", "-c", "rockchiprv1126b", "sget", "DAC Digital"],
        ["amixer", "-c", "rockchiprv1126b", "sset", "Power Amplifier", "On"],
        ["amixer", "-c", "rockchiprv1126b", "sget", "Power Amplifier"],
        ["amixer", "-c", "rockchiprv1126b", "sset", "Power Amplifier", "Off"],
        ["amixer", "-c", "rockchiprv1126b", "sget", "Power Amplifier"],
    ]

    # M04: exact round-trip across every integer 0..100 for ceilings 100, 101, 127, 255, and 510.
    for max_raw in (100, 101, 127, 255, 510):
        b = AlsaSubprocessBackend(volume_max_raw=max_raw)
        for pct in range(101):
            b.set_volume(pct)
            assert b.get_volume() == pct
        assert hw_raw["val"] == max_raw  # 100% hits exact max_raw ceiling

    # D4(b): overdrive hardware register (>255 within Limits 0-510) clamps cleanly to 100%.
    hw_raw["val"] = 306
    assert backend.get_volume() == 100

    # Values outside hardware Limits still raise DeviceControlError.
    hw_raw["val"] = 600
    with pytest.raises(DeviceControlError):
        backend.get_volume()

    # M05: configured volume_max_raw exceeding physical Limits or non-zero lower limit is rejected before write.
    hw_raw["val"] = 255
    for bad_max in (511, 600):
        seen_before = len(seen_runs)
        b_over = AlsaSubprocessBackend(volume_max_raw=bad_max)
        with pytest.raises(DeviceControlError, match="incompatible with mixer limits"):
            b_over.set_volume(100)
        # Must NOT have issued an out-of-range sset command.
        assert all(c[3] != "sset" for c in seen_runs[seen_before:])
        with pytest.raises(DeviceControlError, match="incompatible with mixer limits"):
            b_over.get_volume()

    hw_limits.update({"lo": 0, "hi": 127})
    hw_raw["val"] = 64
    b_too_high = AlsaSubprocessBackend(volume_max_raw=255)
    with pytest.raises(DeviceControlError, match="incompatible with mixer limits"):
        b_too_high.set_volume(50)

    hw_limits.update({"lo": 10, "hi": 510})
    hw_raw["val"] = 255
    b_nonzero_min = AlsaSubprocessBackend(volume_max_raw=255)
    with pytest.raises(DeviceControlError, match="incompatible with mixer limits"):
        b_nonzero_min.set_volume(50)

    # m01: asymmetric overdrive channels are clamped per-channel to max_raw BEFORE averaging.
    hw_limits.update({"lo": 0, "hi": 510})
    for left, right, expected in [
        (510, 0, 50),     # (255 + 0) / 2 -> 50% (not 100%)
        (306, 204, 90),   # (255 + 204) / 2 -> 90% (not 100%)
        (255, 255, 100),
    ]:
        monkeypatch.setattr(
            S.subprocess, "run",
            lambda *_a, _l=left, _r=right, **_kw: SimpleNamespace(
                returncode=0,
                stdout=(
                    "Simple mixer control 'DAC Digital',0\n"
                    "  Limits: 0 - 510\n"
                    f"  Front Left: {_l} [50%]\n"
                    f"  Front Right: {_r} [50%]\n"
                ),
                stderr="",
            ),
        )
        assert backend.get_volume() == expected

    # Invalid channel exceeding hardware Limits still raises DeviceControlError (never silently clamped).
    monkeypatch.setattr(
        S.subprocess, "run",
        lambda *_a, **_kw: SimpleNamespace(
            returncode=0,
            stdout=(
                "Simple mixer control 'DAC Digital',0\n"
                "  Limits: 0 - 510\n"
                "  Front Left: 600 [118%]\n"
                "  Front Right: 100 [20%]\n"
            ),
            stderr="",
        ),
    )
    with pytest.raises(DeviceControlError):
        backend.get_volume()

    # R2-M02 & R3-M02: missing, malformed, numeric-corrupted, or capture-only Limits MUST fail raw mode
    # on both read and write (never mark _limits_validated or issue sset).
    for bad_limits_out in (
        "Simple mixer control 'DAC Digital',0\n  Front Left: 64 [50%]\n  Front Right: 64 [50%]\n",
        "Simple mixer control 'DAC Digital',0\n  Limits: unavailable\n  Front Left: 64 [50%]\n",
        "Simple mixer control 'DAC Digital',0\n  Limits: Capture 0 - 510\n  Front Left: 64 [50%]\n",
        "Simple mixer control 'DAC Digital',0\n  Limits: 0 - 510oops\n  Front Left: 64 [50%]\n",
        "Simple mixer control 'DAC Digital',0\n  Limits: Playback 0 - 510.5\n  Front Left: 64 [50%]\n",
        "Simple mixer control 'DAC Digital',0\n  Limits: invalid 0 - 510\n  Front Left: 64 [50%]\n",
        "Simple mixer control 'DAC Digital',0\n  Limits: Playback 0 - 510 Capture bad\n  Front Left: 64 [50%]\n",
    ):
        bad_cmds: list[list[str]] = []

        def fake_bad_limits(cmd, _out=bad_limits_out, _cmds=bad_cmds, **_kw):
            _cmds.append(cmd)
            return SimpleNamespace(returncode=0, stdout=_out, stderr="")

        monkeypatch.setattr(S.subprocess, "run", fake_bad_limits)
        b_bad = AlsaSubprocessBackend(volume_max_raw=255)
        with pytest.raises(DeviceControlError, match="physical playback mixer limits"):
            b_bad.get_volume()
        with pytest.raises(DeviceControlError, match="physical playback mixer limits"):
            b_bad.set_volume(50)
        assert all(c[3] != "sset" for c in bad_cmds)

    # Previously validated backend encountering incompatible limits OR nonzero sget exit on get_volume()
    # invalidates _limits_validated so subsequent set_volume() re-validates and never issues sset (R3-M01).
    seq_responses = [
        SimpleNamespace(
            returncode=0,
            stdout="Simple mixer control 'DAC Digital',0\n  Limits: 0 - 510\n  Front Left: 255 [50%]\n",
            stderr="",
        ),
        SimpleNamespace(returncode=1, stdout="", stderr="Unable to find simple control"),
        SimpleNamespace(
            returncode=0,
            stdout="Simple mixer control 'DAC Digital',0\n  Limits: 0 - 127\n  Front Left: 64 [50%]\n",
            stderr="",
        ),
        SimpleNamespace(
            returncode=0,
            stdout="Simple mixer control 'DAC Digital',0\n  Limits: 0 - 510\n  Front Left: 255 [50%]\n",
            stderr="",
        ),
        SimpleNamespace(
            returncode=0,
            stdout="Simple mixer control 'DAC Digital',0\n  Limits: 0 - 127\n  Front Left: 64 [50%]\n",
            stderr="",
        ),
        SimpleNamespace(
            returncode=0,
            stdout="Simple mixer control 'DAC Digital',0\n  Limits: 0 - 127\n  Front Left: 64 [50%]\n",
            stderr="",
        ),
    ]
    seq_cmds: list[list[str]] = []

    def fake_seq(cmd, **_kw):
        seq_cmds.append(cmd)
        return seq_responses.pop(0)

    monkeypatch.setattr(S.subprocess, "run", fake_seq)
    b_reval = AlsaSubprocessBackend(volume_max_raw=255)
    assert b_reval.get_volume() == 100
    assert b_reval._limits_validated is True
    # Subprocess nonzero exit in get_volume() clears _limits_validated (R3-M01).
    with pytest.raises(DeviceControlError, match="amixer exited with 1"):
        b_reval.get_volume()
    assert b_reval._limits_validated is False
    with pytest.raises(DeviceControlError, match="incompatible with mixer limits"):
        b_reval.set_volume(50)
    # Re-validate cleanly, then fail on incompatible limits in get_volume() -> also clears flag.
    assert b_reval.get_volume() == 100
    assert b_reval._limits_validated is True
    with pytest.raises(DeviceControlError, match="incompatible with mixer limits"):
        b_reval.get_volume()
    assert b_reval._limits_validated is False
    with pytest.raises(DeviceControlError, match="incompatible with mixer limits"):
        b_reval.set_volume(50)
    assert all(c[3] != "sset" for c in seq_cmds)

    # R4-M01 & R5-m01: TransportError (TimeoutExpired / OSError) and DeviceControlError on BOTH
    # get_volume() and set_volume() clear _limits_validated so subsequent set_volume() re-validates
    # and rejects incompatible limits before issuing another sset.
    import subprocess as _sp

    valid_sget = SimpleNamespace(
        returncode=0,
        stdout="Simple mixer control 'DAC Digital',0\n  Limits: 0 - 510\n  Front Left: 255 [50%]\n",
        stderr="",
    )
    incompat_sget = SimpleNamespace(
        returncode=0,
        stdout="Simple mixer control 'DAC Digital',0\n  Limits: 0 - 127\n  Front Left: 64 [50%]\n",
        stderr="",
    )
    for op_name in ("get", "set"):
        for fail_resp, expected_exc in (
            (_sp.TimeoutExpired(cmd=["amixer"], timeout=5.0), TransportError),
            (OSError("amixer spawn failed"), TransportError),
            (SimpleNamespace(returncode=1, stdout="", stderr="mixer error"), DeviceControlError),
        ):
            t_cmds: list[list[str]] = []
            t_responses: list[object] = [valid_sget, fail_resp, incompat_sget]

            def fake_transport(cmd, _cmds=t_cmds, _resps=t_responses, **_kw):
                _cmds.append(cmd)
                nxt = _resps.pop(0)
                if isinstance(nxt, BaseException):
                    raise nxt
                return nxt

            monkeypatch.setattr(S.subprocess, "run", fake_transport)
            b_tr = AlsaSubprocessBackend(volume_max_raw=255)
            assert b_tr.get_volume() == 100
            assert b_tr._limits_validated is True
            with pytest.raises(expected_exc):
                if op_name == "get":
                    b_tr.get_volume()
                else:
                    b_tr.set_volume(50)
            assert b_tr._limits_validated is False
            with pytest.raises(DeviceControlError, match="incompatible with mixer limits"):
                b_tr.set_volume(100)
            sset_calls = [c for c in t_cmds if c[3] == "sset"]
            assert len(sset_calls) == (0 if op_name == "get" else 1)

    # R6-m01, R7-m01, R8-M01, R8-m01, R9-M02: malformed stereo channel, competing prefixes/labels,
    # competing raw ints, decimal corruption, missing colon, or invalid Capture must fail closed & clear cache.
    for bad_chan_out in (
        "Simple mixer control 'DAC Digital',0\n  Limits: 0 - 510\n  Front Left: 255 [50%]\n  Front Right: invalid [20%]\n",
        "Simple mixer control 'DAC Digital',0\n  Limits: 0 - 510\n  Front Left: 255.5 [50%]\n  Front Right: 255 [50%]\n",
        "Simple mixer control 'DAC Digital',0\n  Limits: 0 - 510\n  Front Left: Playback 255 [50%]\n  Front Right: invalid [20%]\n",
        "Simple mixer control 'DAC Digital',0\n  Limits: 0 - 510\n  Front Left: Playback 255 [50%]\n  Front Right: 255.5 [50%]\n",
        "Simple mixer control 'DAC Digital',0\n  Limits: 0 - 510\n  Front Left: Playback 255 [50%]\n  Front Right: 0 255 [50%]\n",
        "Simple mixer control 'DAC Digital',0\n  Limits: 0 - 510\n  Front Left: Playback 255 [50%]\n  Front Right 255 [50%]\n",
        "Simple mixer control 'DAC Digital',0\n  Limits: 0 - 510\n  Front Left: Playback 255 [50%]\n  Front Right: invalid Capture 100 [50%]\n",
        "Simple mixer control 'DAC Digital',0\n  Limits: 0 - 510\n  Mono: 0 Playback 255 [50%]\n",
        "Simple mixer control 'DAC Digital',0\n  Limits: 0 - 510\n  Mono: Playback 255 [50%] Capture 10 [5%] Playback 0 [0%]\n",
    ):
        c_resps = [valid_sget, SimpleNamespace(returncode=0, stdout=bad_chan_out, stderr="")]
        monkeypatch.setattr(S.subprocess, "run", lambda *_a, _r=c_resps, **_kw: _r.pop(0))
        b_mc = AlsaSubprocessBackend(volume_max_raw=255)
        assert b_mc.get_volume() == 100
        assert b_mc._limits_validated is True
        with pytest.raises(DeviceControlError):
            b_mc.get_volume()
        assert b_mc._limits_validated is False

    # R8-m01 & R9-M02: malformed percentage annotation or competing prefix in percentage mode raises DeviceControlError.
    for bad_pct_out in (
        "Simple mixer control 'DAC',0\n  Front Left: Playback 255 [50%]\n  Front Right: [oops%] [50%]\n",
        "Simple mixer control 'DAC',0\n  Mono: 0 Playback 255 [50%]\n",
    ):
        monkeypatch.setattr(
            S.subprocess, "run",
            lambda *_a, _out=bad_pct_out, **_kw: SimpleNamespace(returncode=0, stdout=_out, stderr=""),
        )
        with pytest.raises(DeviceControlError):
            AlsaSubprocessBackend(volume_max_raw=None).get_volume()

    # Valid mixed Playback/unlabeled channels are BOTH included in the average (255 & 0 -> 50%).
    monkeypatch.setattr(
        S.subprocess, "run",
        lambda *_a, **_kw: SimpleNamespace(
            returncode=0,
            stdout=(
                "Simple mixer control 'DAC Digital',0\n"
                "  Limits: 0 - 510\n"
                "  Front Left: Playback 255 [50%]\n"
                "  Front Right: 0 [0%]\n"
            ),
            stderr="",
        ),
    )
    assert AlsaSubprocessBackend(volume_max_raw=255).get_volume() == 50

    # R6-M01: custom mixer_card / volume_control without explicit volume_max_raw keeps percentage
    # semantics (compatible with both smaller 0-127 and larger 0-1023 physical ranges).
    for custom_kwargs, limits_hi, sample_raw, sample_pct in (
        ({"mixer_card": "othercard", "volume_control": "Master"}, 127, 64, 50),
        ({"mixer_card": "rockchiprv1126b", "volume_control": "Master"}, 1023, 1023, 100),
    ):
        custom_cmds: list[list[str]] = []

        def fake_custom(cmd, _cmds=custom_cmds, _hi=limits_hi, _raw=sample_raw, _pct=sample_pct, **_kw):
            _cmds.append(cmd)
            if cmd[3] == "sget":
                return SimpleNamespace(
                    returncode=0,
                    stdout=(
                        f"Simple mixer control '{cmd[4]}',0\n"
                        f"  Limits: 0 - {_hi}\n"
                        f"  Front Left: {_raw} [{_pct}%]\n"
                    ),
                    stderr="",
                )
            return SimpleNamespace(returncode=0, stdout="", stderr="")

        monkeypatch.setattr(S.subprocess, "run", fake_custom)
        b_custom = AlsaSubprocessBackend(**custom_kwargs)
        assert b_custom.volume_max_raw is None
        b_custom.set_volume(sample_pct)
        assert b_custom.get_volume() == sample_pct
        assert custom_cmds[0] == [
            "amixer", "-c", custom_kwargs["mixer_card"], "sset", custom_kwargs["volume_control"], f"{sample_pct}%"
        ]
        # AudioSink with same custom card/control resolves volume_max_raw=None too.
        with AudioSink(backend=_FakeBackend(), **custom_kwargs) as custom_sink:
            assert custom_sink.volume_max_raw is None


def test_alsa_volume_and_amp_parsers_cover_pswitch_mixed_lines_and_pct_mode(monkeypatch):
    # 1. Mixed Playback + Capture on same line in raw mode ignores Capture value (230).
    monkeypatch.setattr(
        S.subprocess, "run",
        lambda *_a, **_kw: SimpleNamespace(
            returncode=0,
            stdout=(
                "Simple mixer control 'Master',0\n"
                "  Limits: Playback 0 - 255 Capture 0 - 255\n"
                "  Front Left: Playback 153 [60%] Capture 230 [90%]\n"
                "  Front Right: Playback 204 [80%] Capture 230 [90%]\n"
            ),
            stderr="",
        ),
    )
    backend = AlsaSubprocessBackend(volume_max_raw=255)
    assert backend.get_volume() == 70  # avg(153, 204) = 178.5 -> 70%

    # 2. volume_max_raw=None uses ALSA percentage mode & ignores Capture percentage.
    seen_pct_cmds: list[list[str]] = []

    def fake_pct_run(cmd, **_kw):
        seen_pct_cmds.append(cmd)
        if "sget" in cmd:
            return SimpleNamespace(
                returncode=0,
                stdout=(
                    "Simple mixer control 'DAC',0\n"
                    "  Front Left: Playback 26 [10%] [-40.00dB] Capture 230 [90%]\n"
                    "  Front Right: Playback 51 [20%] [-30.00dB]\n"
                    "  Capture Left: Capture 230 [90%] [0.00dB]\n"
                ),
                stderr="",
            )
        return SimpleNamespace(returncode=0, stdout="", stderr="")

    monkeypatch.setattr(S.subprocess, "run", fake_pct_run)
    pct_backend = AlsaSubprocessBackend(volume_max_raw=None)
    pct_backend.set_volume(80)
    assert pct_backend.get_volume() == 15
    assert seen_pct_cmds[0] == ["amixer", "-c", "rockchiprv1126b", "sset", "DAC Digital", "80%"]

    # Out-of-range percentage & non-zero exit both raise DeviceControlError.
    monkeypatch.setattr(
        S.subprocess, "run",
        lambda *_a, **_kw: SimpleNamespace(returncode=0, stdout="Mono: 300 [150%]\n", stderr=""),
    )
    with pytest.raises(DeviceControlError):
        pct_backend.get_volume()

    monkeypatch.setattr(
        S.subprocess, "run",
        lambda *_a, **_kw: SimpleNamespace(returncode=1, stdout="", stderr="No such control"),
    )
    with pytest.raises(DeviceControlError):
        backend.set_volume(50)

    # 3. D2: pswitch [on]/[off] compatibility for get_amp_enabled() (mono & mixed lines).
    for out, expected in [
        (
            "Simple mixer control 'Power Amplifier',0\n"
            "  Capabilities: pswitch pswitch-joined\n"
            "  Playback channels: Mono\n"
            "  Mono: Playback [on]\n",
            True,
        ),
        (
            "Simple mixer control 'Power Amplifier',0\n"
            "  Capabilities: pswitch pswitch-joined\n"
            "  Playback channels: Mono\n"
            "  Mono: Playback [off]\n",
            False,
        ),
        (
            "Simple mixer control 'Speaker',0\n"
            "  Front Left: Playback 100 [79%] [off] Capture [on]\n"
            "  Front Right: Playback 100 [79%] [off] Capture [on]\n",
            False,
        ),
        (
            "Simple mixer control 'Power Amplifier',0\n"
            "  Front Left: Playback [off]\n"
            "  Front Right: [on] Capture [off]\n",
            True,
        ),
        (
            "Simple mixer control 'Power Amplifier',0\n"
            "  Front Right: Capture [off] Playback [on]\n",
            True,
        ),
    ]:
        monkeypatch.setattr(
            S.subprocess, "run",
            lambda *_a, _out=out, **_kw: SimpleNamespace(returncode=0, stdout=_out, stderr=""),
        )
        assert backend.get_amp_enabled() is expected

    # Invalid enum state, truncated multi-item enum (R8-M02), stray/malformed lines alongside enum (R9-m01),
    # competing playback prefixes/duplicates (R9-M02), missing colon (R8-M01) all raise DeviceControlError.
    for bad_out in (
        "Simple mixer control 'Power Amplifier',0\n  Items: 'Off' 'Standby'\n  Item0: 'Standby'\n",
        "Simple mixer control 'Power Amplifier',0\n  Capabilities: enum\n  Items: 'Off' 'On'\n",
        "Simple mixer control 'Power Amplifier',0\n  Capabilities: enum\n  Items: 'Off' 'On'\n  Mono: Playback [on]\n",
        "Simple mixer control 'Power Amplifier',0\n  Capabilities: enum\n  Items: 'Off' 'On'\n  Mono: Playback [off]\n",
        "Simple mixer control 'Power Amplifier',0\n  Item0: 'Off'\n  Item1: 'On\n",
        "Simple mixer control 'Power Amplifier',0\n  Item0: 'Off'\n  Front Left: [on]\n",
        "Simple mixer control 'Power Amplifier',0\n  Item0: 'Off'\n  Capture Left: Capture [off]\n",
        "Simple mixer control 'Power Amplifier',0\n  Item0: 'Off'\n  Front Right [on]\n",
        "Simple mixer control 'Power Amplifier',0\n  Mono: [on] Playback [off]\n",
        "Simple mixer control 'Power Amplifier',0\n  Mono: Playback [off] Capture [off] Playback [on]\n",
        "Simple mixer control 'Power Amplifier',0\n  Front Left: Playback [off]\n  Front Right: Playback [invalid]\n",
        "Simple mixer control 'Power Amplifier',0\n  Playback channels: Front Left - Front Right\n  Front Left: Playback [off]\n  Front Right [on]\n",
    ):
        monkeypatch.setattr(
            S.subprocess, "run",
            lambda *_a, _out=bad_out, **_kw: SimpleNamespace(returncode=0, stdout=_out, stderr=""),
        )
        with pytest.raises(DeviceControlError):
            backend.get_amp_enabled()

    # Shutdown and idle sweep issue idempotent sset Off directly without depending on sget parsing.
    shut_cmds: list[list[str]] = []
    monkeypatch.setattr(
        S.subprocess, "run",
        lambda cmd, **_kw: (shut_cmds.append(cmd), SimpleNamespace(returncode=0, stdout="", stderr=""))[1],
    )
    sink_s = AudioSink(auto_amp=True)
    sink_s.set_amp_enabled(True)
    sink_s.close()
    assert [c[3:] for c in shut_cmds] == [
        ["sset", "Power Amplifier", "On"],
        ["sset", "Power Amplifier", "Off"],
    ]

    idle_cmds: list[list[str]] = []
    monkeypatch.setattr(
        S.subprocess, "run",
        lambda cmd, **_kw: (idle_cmds.append(cmd), SimpleNamespace(returncode=0, stdout="", stderr=""))[1],
    )
    clk = _FakeClock(start=300.0)
    with AudioSink(idle_amp_off_sec=5.0, clock=clk) as sink_i:
        sink_i.set_amp_enabled(True)
        clk.advance(6.0)
        deadline = time.monotonic() + 2.0
        while sink_i.amp_enabled is not False and time.monotonic() < deadline:
            time.sleep(0.01)
        assert sink_i.amp_enabled is False
    assert [c[3:] for c in idle_cmds] == [
        ["sset", "Power Amplifier", "On"],
        ["sset", "Power Amplifier", "Off"],
    ]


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
        {"volume_max_raw": 0},
        {"volume_max_raw": -10},
        {"volume_max_raw": 1},
        {"volume_max_raw": 50},
        {"volume_max_raw": 99},
        {"volume_max_raw": True},
        {"volume_max_raw": 255.0},
    ):
        with pytest.raises(ConfigurationError):
            AudioSink(backend=_FakeBackend(), **bad)

    for bad_raw in (0, -1, 1, 50, 99, True, 255.0, "255"):
        with pytest.raises(ConfigurationError):
            AlsaSubprocessBackend(volume_max_raw=bad_raw)  # type: ignore[arg-type]
