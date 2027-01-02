"""AudioSink adapter for reCamera Pro (Rockchip RV1126B) speaker playback.

Provides:
  1. Format/channel validation & mono<->stereo S16_LE PCM adaptation plus WAV
     playback validation (prevents bare ``hw:`` open failures on parameter
     mismatch).
  2. Single-process exclusive Audio Focus arbitration with explicit priorities
     (``INTERCOM > EMERGENCY > PROMPT``) and policies (``preempt``, ``queue``,
     ``drop_if_busy``) plus streaming intercom sessions (``open_stream``).
     A single unified ownership reservation spans opening, active playback, and
     draining/aborts so two backend sessions can never overlap.
  3. Hardware mixer & power amplifier control via ``amixer -c <card>``
     (``DAC Digital`` mapped linearly onto the safe ``0..255`` / ``0.00 dB``
     range by default via ``volume_max_raw``, and ``Power Amplifier`` enum
     ``'On'/'Off'`` for onboard NS4150B), with optional idle auto-amp-off and
     exponential backoff on mixer failure.
  4. Injectable :class:`PlaybackBackend` so all arbitration, conversion, mixer,
     and failure-recovery paths are unit-testable without sound hardware.
"""
from __future__ import annotations

import math
import os
import threading
import time
from dataclasses import dataclass
from enum import Enum, IntEnum
from typing import Callable, Optional

from ._audio_alsa import (
    AlsaSubprocessBackend,
    AlsaSubprocessSession,
    DEFAULT_AMP_CONTROL,
    DEFAULT_MIXER_CARD,
    DEFAULT_SPEAKER_DEVICE,
    DEFAULT_VOLUME_CONTROL,
    DEFAULT_VOLUME_MAX_RAW,
    PlaybackBackend,
    PlaybackSession,
    _UNSET,
    _resolve_volume_max_raw,
    _validate_token,
    adapt_pcm_channels,
    load_wav_pcm,
)
from kit.diagnostics import WarningLimiter, get_logger
from kit.errors import (
    AdapterError,
    ConfigurationError,
    InputValidationError,
    ResourceBusyError,
    ResourceTimeoutError,
)


log = get_logger("adapters.audio_sink")
_STREAM_CHUNK_BYTES = 6400  # 100 ms @ 16 kHz / 2ch / S16_LE


class AudioPriority(IntEnum):
    """Explicit single-process playback focus priority."""

    PROMPT = 10
    EMERGENCY = 20
    INTERCOM = 30


class FocusPolicy(str, Enum):
    """Arbitration policy when the speaker is already busy."""

    PREEMPT = "preempt"
    QUEUE = "queue"
    DROP_IF_BUSY = "drop_if_busy"


def _coerce_priority(priority: AudioPriority | int) -> AudioPriority:
    if isinstance(priority, AudioPriority):
        return priority
    if isinstance(priority, bool) or not isinstance(priority, int):
        raise InputValidationError(
            f"invalid audio priority: {priority!r}",
            operation="audio_sink.validate",
            details={"priority": repr(priority)},
        )
    try:
        return AudioPriority(priority)
    except ValueError as exc:
        raise InputValidationError(
            f"unknown AudioPriority value: {priority!r}",
            operation="audio_sink.validate",
            details={"priority": priority},
        ) from exc


def _coerce_policy(policy: FocusPolicy | str) -> FocusPolicy:
    if isinstance(policy, FocusPolicy):
        return policy
    if isinstance(policy, str):
        try:
            return FocusPolicy(policy.strip().lower())
        except ValueError:
            pass
    raise InputValidationError(
        f"invalid focus policy: {policy!r}",
        operation="audio_sink.validate",
        details={"policy": repr(policy)},
    )


class PlayHandle:
    """Lifecycle handle returned by :meth:`AudioSink.play_pcm` and ``play_wav``."""

    def __init__(
        self,
        *,
        accepted: bool,
        priority: AudioPriority,
        status: str,
        cancel_cb: Optional[Callable[[], bool]] = None,
    ) -> None:
        self.accepted = accepted
        self.priority = priority
        self._status = status
        self._error: Optional[BaseException] = None
        self._done = threading.Event()
        self._lock = threading.Lock()
        self._cancel_cb = cancel_cb
        if not accepted:
            self._done.set()

    @property
    def status(self) -> str:
        with self._lock:
            return self._status

    @property
    def error(self) -> Optional[BaseException]:
        with self._lock:
            return self._error

    def _set_status(
        self, status: str, *, error: Optional[BaseException] = None, terminal: bool = False
    ) -> None:
        with self._lock:
            self._status = status
            if error is not None:
                self._error = error
        if terminal:
            self._done.set()

    def wait(self, timeout: Optional[float] = None) -> bool:
        return self._done.wait(timeout=timeout)

    def cancel(self) -> bool:
        return self._cancel_cb() if self._cancel_cb is not None else False


@dataclass
class _Reservation:
    """Unified queue entry & active owner record for both PCM items and streams."""

    kind: str  # "item" | "stream"
    seq: int
    priority: AudioPriority
    pcm: bytes = b""
    handle: Optional[PlayHandle] = None
    stream: Optional["AudioStream"] = None
    session: Optional[PlaybackSession] = None
    state: str = "queued"  # queued | opening | active | closing | done
    preempted: bool = False
    cancelled: bool = False

    @property
    def sort_key(self) -> tuple[int, int]:
        return (-int(self.priority), self.seq)


class AudioStream:
    """Exclusive streaming playback session (e.g. two-way intercom audio)."""

    def __init__(
        self,
        sink: "AudioSink",
        owner: _Reservation,
        *,
        priority: AudioPriority,
        channels: int,
        sample_rate: int,
    ) -> None:
        self._sink = sink
        self._owner = owner
        self.priority = priority
        self.channels = channels
        self.sample_rate = sample_rate
        self._write_lock = threading.Lock()
        self._closing = False
        self._closed = False
        self._failed = False

    @property
    def active(self) -> bool:
        with self._sink._cond:
            return (
                not self._closing
                and not self._closed
                and not self._failed
                and not self._owner.preempted
                and not self._owner.cancelled
                and self._owner.state == "active"
            )

    @property
    def preempted(self) -> bool:
        return self._owner.preempted

    def write(self, pcm: bytes) -> None:
        adapted = adapt_pcm_channels(pcm, self.channels, self._sink.channels, 2)
        if not adapted:
            return
        with self._write_lock:
            with self._sink._cond:
                if self._owner.preempted:
                    raise ResourceBusyError(
                        "audio stream was preempted by higher-priority playback",
                        operation="audio_sink.stream.write",
                        code="audio_focus_preempted",
                    )
                if (self._closing or self._closed or self._failed
                        or self._owner.cancelled or self._owner.state != "active"):
                    raise AdapterError(
                        "audio stream is closed",
                        operation="audio_sink.stream.write",
                        code="stream_closed",
                    )
                session = self._owner.session
            if session is None:
                raise AdapterError(
                    "audio stream has no active playback session",
                    operation="audio_sink.stream.write",
                    code="stream_not_open",
                )
            try:
                session.write(adapted)
            except Exception:
                if self._owner.preempted:
                    raise ResourceBusyError(
                        "audio stream was preempted by higher-priority playback",
                        operation="audio_sink.stream.write",
                        code="audio_focus_preempted",
                    ) from None
                # Terminal backend write failure: abort/reap session and release focus.
                self._failed = True
                self._sink._close_stream(self, force_abort=True)
                raise

    def close(self, *, timeout: float = 5.0) -> None:
        """Close the stream, escalating to abort if a concurrent write stalls."""
        if (isinstance(timeout, bool) or not isinstance(timeout, (int, float))
                or not math.isfinite(timeout) or timeout < 0):
            raise InputValidationError(
                "timeout must be a non-negative finite number",
                operation="audio_sink.stream.close",
            )
        with self._sink._cond:
            self._closing = True
        if self._write_lock.acquire(timeout=float(timeout)):
            try:
                self._sink._close_stream(self, force_abort=False)
            finally:
                self._write_lock.release()
        else:
            # A writer is stalled on a blocked pipe: abort child first to unblock it,
            # then confirm writer exit before releasing focus.
            self._sink._close_stream(
                self, force_abort=True, wait_writer_timeout=max(0.5, float(timeout))
            )

    def __enter__(self) -> "AudioStream":
        return self

    def __exit__(self, exc_type, _exc, _tb) -> None:
        try:
            self.close()
        except Exception:
            if exc_type is None:
                raise


class AudioSink:
    """Thread-safe speaker playback adapter with focus arbitration & mixer control.

    Amplifier ownership:
      * On reCamera Pro (Rockchip ``snd_soc_rk_dsm``), closing the ALSA PCM
        playback handle automatically resets ``Power Amplifier`` back to
        ``'Off'``. Accordingly, ``AudioSink`` invalidates its cached PA state
        when a playback session ends and re-asserts PA ``'On'`` before each new
        stream when ``auto_amp=True``.
      * When ``idle_amp_off_sec`` is set, ``AudioSink`` also runs an idle
        safety sweep after ``idle_amp_off_sec`` of inactivity, issuing an
        idempotent PA ``'Off'`` command if PA was enabled and not yet confirmed
        off (useful for manual :meth:`set_amp_enabled` calls or boards whose
        driver does not auto-disable PA on stream close).
      * When ``auto_amp=False`` and ``idle_amp_off_sec=None`` (default),
        amplifier power is caller-managed via :meth:`set_amp_enabled` (or
        kernel-managed during active PCM streams).
    """

    def __init__(
        self,
        device: str = DEFAULT_SPEAKER_DEVICE,
        *,
        sample_rate: int = 16000,
        channels: int = 2,
        mixer_card: str = DEFAULT_MIXER_CARD,
        volume_control: str = DEFAULT_VOLUME_CONTROL,
        amp_control: str = DEFAULT_AMP_CONTROL,
        volume_max_raw: Optional[int] = _UNSET,  # type: ignore[assignment]
        idle_amp_off_sec: Optional[float] = None,
        auto_amp: Optional[bool] = None,
        max_queue_size: int = 64,
        backend: Optional[PlaybackBackend] = None,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self.device = _validate_token(device, "device", operation="audio_sink.init")
        if isinstance(sample_rate, bool) or not isinstance(sample_rate, int) or sample_rate < 1:
            raise ConfigurationError("sample_rate must be a positive integer", operation="audio_sink.init")
        if isinstance(channels, bool) or not isinstance(channels, int) or channels not in (1, 2):
            raise ConfigurationError("channels must be 1 or 2", operation="audio_sink.init")
        resolved_card = _validate_token(mixer_card, "mixer_card", operation="audio_sink.init")
        resolved_vol_ctrl = _validate_token(volume_control, "volume_control", operation="audio_sink.init")
        resolved_max_raw = _resolve_volume_max_raw(
            volume_max_raw, mixer_card=resolved_card, volume_control=resolved_vol_ctrl
        )
        if idle_amp_off_sec is not None:
            if (isinstance(idle_amp_off_sec, bool)
                    or not isinstance(idle_amp_off_sec, (int, float))
                    or not math.isfinite(idle_amp_off_sec) or idle_amp_off_sec <= 0):
                raise ConfigurationError(
                    "idle_amp_off_sec must be None or a positive finite number",
                    operation="audio_sink.init",
                )
            idle_amp_off_sec = float(idle_amp_off_sec)
        if auto_amp is not None and not isinstance(auto_amp, bool):
            raise ConfigurationError("auto_amp must be None or a bool", operation="audio_sink.init")
        if isinstance(max_queue_size, bool) or not isinstance(max_queue_size, int) or max_queue_size < 1:
            raise ConfigurationError("max_queue_size must be a positive integer", operation="audio_sink.init")

        self.sample_rate = sample_rate
        self.channels = channels
        self.volume_max_raw = resolved_max_raw
        self.idle_amp_off_sec = idle_amp_off_sec
        self.auto_amp = (idle_amp_off_sec is not None) if auto_amp is None else auto_amp
        self.max_queue_size = max_queue_size
        self._clock = clock
        self._backend = backend or AlsaSubprocessBackend(
            mixer_card=resolved_card,
            volume_control=resolved_vol_ctrl,
            amp_control=amp_control,
            volume_max_raw=resolved_max_raw,
        )

        self._cond = threading.Condition(threading.RLock())
        self._mixer_lock = threading.Lock()
        self._warnings = WarningLimiter(log, limit=3)
        self._waiters: list[_Reservation] = []
        self._owner: Optional[_Reservation] = None
        self._seq = 0
        self._amp_enabled: Optional[bool] = None
        self._amp_epoch: int = 0
        self._amp_needs_idle_off: bool = False
        self._idle_since: Optional[float] = None
        self._amp_retry_after: float = 0.0
        self._amp_failures: int = 0
        self._faulted = False
        self._closed = False
        self._shutdown_complete = False

        self._worker = threading.Thread(target=self._worker_loop, name="recamera-audio-sink", daemon=True)
        self._worker.start()

    # -- Mixer & Power Amplifier --------------------------------------------- #
    def set_volume(self, percent: int) -> None:
        if isinstance(percent, bool) or not isinstance(percent, int) or not 0 <= percent <= 100:
            raise InputValidationError(
                "volume percent must be an integer in [0, 100]",
                operation="audio_sink.set_volume",
                details={"percent": repr(percent)},
            )
        with self._mixer_lock:
            self._backend.set_volume(percent)

    def get_volume(self) -> int:
        with self._mixer_lock:
            return self._backend.get_volume()

    def set_amp_enabled(self, enabled: bool) -> None:
        if not isinstance(enabled, bool):
            raise InputValidationError("enabled must be a bool", operation="audio_sink.set_amp")
        with self._mixer_lock:
            with self._cond:
                if enabled and self._closed:
                    raise AdapterError(
                        "AudioSink is closed",
                        operation="audio_sink.set_amp",
                        code="sink_closed",
                    )
                epoch = self._amp_epoch
                if enabled:
                    # Pre-arm cleanup obligation & clear cached state before hardware I/O
                    # so an ambiguous transport failure still reconciles PA on idle/shutdown.
                    self._amp_needs_idle_off = True
                    self._amp_enabled = None
                    if self._is_idle_locked():
                        self._idle_since = self._clock()
                    self._cond.notify_all()
            try:
                self._backend.set_amp_enabled(enabled)
            except Exception:
                with self._cond:
                    self._amp_enabled = None
                    self._cond.notify_all()
                raise
            with self._cond:
                if enabled:
                    self._amp_needs_idle_off = True
                    # Reject stale publication (True or prior False) if a stream closed mid-write.
                    self._amp_enabled = True if self._amp_epoch == epoch else None
                    self._amp_failures = 0
                    self._amp_retry_after = 0.0
                    self._idle_since = self._clock() if self._is_idle_locked() else None
                else:
                    self._amp_enabled = False
                    self._amp_needs_idle_off = False
                    self._amp_failures = 0
                    self._amp_retry_after = 0.0
                    self._idle_since = None
                self._cond.notify_all()

    def get_amp_enabled(self) -> Optional[bool]:
        """Query live power-amplifier state from the backend when supported.

        Returns the live hardware boolean on :class:`AlsaSubprocessBackend`
        (which queries ``amixer sget``), updating the cached state unless a
        playback session terminated concurrently; falls back to the last known
        cached state (or ``None`` if unknown) for custom backends that do not
        implement ``get_amp_enabled()``.
        """
        with self._mixer_lock:
            with self._cond:
                epoch = self._amp_epoch
            live = self._backend.get_amp_enabled()
            with self._cond:
                if live is None or self._amp_epoch != epoch:
                    return self._amp_enabled
                # Observation updates the epoch-fenced cache only; it never cancels
                # an outstanding managed PA cleanup obligation (_amp_needs_idle_off).
                self._amp_enabled = live
                self._cond.notify_all()
                return live

    def _ensure_amp_on(self, owner: Optional[_Reservation] = None) -> None:
        if not self.auto_amp:
            if self.idle_amp_off_sec is not None:
                # Serialize stream startup against any in-flight idle PA sweep so
                # a delayed idle amp-off cannot disable PA after playback starts.
                with self._mixer_lock:
                    pass
            return
        with self._mixer_lock:
            with self._cond:
                if self._closed or (owner is not None and (owner.preempted or owner.cancelled)):
                    raise _PlaybackInterrupted()
                # Pre-arm cleanup obligation before hardware I/O so an ambiguous
                # enable failure (e.g. timeout after PA flipped On) still reconciles.
                self._amp_needs_idle_off = True
                self._amp_enabled = None
            # Always assert PA On before opening a new stream rather than trusting
            # cached state: snd_soc_rk_dsm resets PA to Off when aplay closes.
            self._backend.set_amp_enabled(True)
            with self._cond:
                self._amp_enabled = True
                self._amp_needs_idle_off = True
                self._amp_failures = 0
                self._amp_retry_after = 0.0

    def _auto_amp_off_if_idle(self) -> None:
        if self.idle_amp_off_sec is None:
            return
        with self._mixer_lock:
            with self._cond:
                now = self._clock()
                if (self._closed or not self._is_idle_locked() or not self._amp_needs_idle_off
                        or self._idle_since is None
                        or now - self._idle_since < self.idle_amp_off_sec
                        or now < self._amp_retry_after):
                    return
            try:
                self._backend.set_amp_enabled(False)
            except Exception as exc:
                with self._cond:
                    self._amp_failures += 1
                    delay = min(60.0, 1.0 * (2 ** min(self._amp_failures - 1, 6)))
                    self._amp_retry_after = self._clock() + delay
                self._warnings.warning("idle_amp_off", "idle amp-off failed (retry in %.1fs): %s", delay, exc)
                return
            with self._cond:
                self._amp_enabled = False
                self._amp_needs_idle_off = False
                self._idle_since = None
                self._amp_failures = 0
                self._amp_retry_after = 0.0

    # -- Focus & Ownership helpers ------------------------------------------- #
    def _is_idle_locked(self) -> bool:
        return self._owner is None and not self._waiters

    def _top_waiter_locked(self) -> Optional[_Reservation]:
        if not self._waiters:
            return None
        return min(self._waiters, key=lambda r: r.sort_key)

    def _request_preempt_locked(
        self, *, preempt: bool = True
    ) -> tuple[Optional[PlaybackSession], Optional[_Reservation]]:
        """Mark active owner for interruption; returns (session, stream_owner_to_finalize)."""
        owner = self._owner
        if owner is None:
            return None, None
        if preempt:
            owner.preempted = True
        else:
            owner.cancelled = True
        # If an active stream is sitting between writes, or a previously faulted
        # owner is being retried during shutdown, the caller takes responsibility
        # for aborting and releasing ownership.
        if (owner.kind == "stream" and owner.state == "active") or (
            not preempt and owner.state == "faulted"
        ):
            owner.state = "closing"
            return owner.session, owner
        return owner.session, None

    def _finish_preempt_unlocked(
        self, session: Optional[PlaybackSession], stream_owner: Optional[_Reservation]
    ) -> None:
        terminated = self._abort_session_unlocked(session)
        if stream_owner is not None:
            stream = stream_owner.stream
            writer_cleared = True
            if terminated and stream is not None:
                if stream._write_lock.acquire(timeout=2.0):
                    stream._write_lock.release()
                else:
                    writer_cleared = False
            with self._cond:
                if terminated and writer_cleared:
                    self._release_owner_locked(stream_owner)
                    released = True
                else:
                    self._mark_faulted_locked(stream_owner)
                    released = False
            if released:
                self._disable_amp_for_shutdown()

    def _abort_session_unlocked(self, session: Optional[PlaybackSession]) -> bool:
        if session is None:
            return True
        try:
            session.abort()
            return True
        except Exception as exc:
            log.warning("aborting active playback session failed: %s", exc)
            return False

    def _mark_faulted_locked(self, owner: _Reservation) -> None:
        """Keep ownership latched when backend termination could not be confirmed."""
        owner.state = "faulted"
        self._faulted = True
        waiters, self._waiters = list(self._waiters), []
        for queued in waiters:
            queued.cancelled = True
            queued.state = "done"
            if queued.handle is not None:
                queued.handle._set_status(
                    "failed",
                    error=AdapterError(
                        "AudioSink faulted after unconfirmed playback termination",
                        operation="audio_sink.abort",
                        code="sink_faulted",
                    ),
                    terminal=True,
                )
        self._cond.notify_all()

    def _disable_amp_for_shutdown(self) -> bool:
        """Turn PA off once no owner remains after close() has started.

        Returns True when PA is confirmed off (or no shutdown disable is owed),
        False when ``set_amp_enabled(False)`` failed so a retryable ``close()``
        can re-attempt cleanup.
        """
        if not (self.auto_amp or self.idle_amp_off_sec is not None):
            return True
        # Fast path: avoid contending on _mixer_lock during normal stream close.
        # _closed transitions monotonically False -> True, and close() always
        # re-invokes _disable_amp_for_shutdown() after _owner clears.
        with self._cond:
            if not self._closed:
                return True
        with self._mixer_lock:
            with self._cond:
                if not self._closed or not self._amp_needs_idle_off:
                    return True
                if self._owner is not None:
                    # Active or faulted owner still holds hardware; cleanup remains owed.
                    return False
            try:
                self._backend.set_amp_enabled(False)
            except Exception as exc:
                log.warning("amp-off during shutdown failed: %s", exc)
                return False
            with self._cond:
                self._amp_enabled = False
                self._amp_needs_idle_off = False
                self._idle_since = None
            return True

    def _release_owner_locked(self, owner: _Reservation) -> None:
        owner.state = "done"
        owner.session = None
        if self._owner is owner:
            self._owner = None
        # Closing the ALSA stream causes snd_soc_rk_dsm to auto-reset PA to Off,
        # so invalidate cached True and bump _amp_epoch to fence in-flight reads.
        self._amp_epoch += 1
        if self._amp_enabled is True:
            self._amp_enabled = None
        if self._is_idle_locked() and self._amp_needs_idle_off:
            self._idle_since = self._clock()
        self._cond.notify_all()

    def _live_item_waiters_locked(self) -> list[_Reservation]:
        return [w for w in self._waiters if w.kind == "item"]

    def _enforce_queue_capacity_locked(self, prio: AudioPriority, *, allow_evict_lower: bool) -> bool:
        items = self._live_item_waiters_locked()
        if len(items) < self.max_queue_size:
            return True
        if not allow_evict_lower:
            return False
        lowest = min(items, key=lambda r: (int(r.priority), -r.seq))
        if prio <= lowest.priority:
            return False
        self._waiters.remove(lowest)
        lowest.cancelled = True
        if lowest.handle is not None:
            lowest.handle._set_status("dropped", terminal=True)
        return True

    def play_pcm(
        self,
        pcm: bytes,
        *,
        channels: int = 1,
        sample_rate: Optional[int] = None,
        priority: AudioPriority = AudioPriority.PROMPT,
        policy: FocusPolicy | str = FocusPolicy.QUEUE,
        wait: bool = False,
        timeout: Optional[float] = None,
    ) -> PlayHandle:
        """Submit S16_LE PCM bytes for exclusive playback under focus arbitration."""
        rate = self.sample_rate if sample_rate is None else sample_rate
        if isinstance(rate, bool) or not isinstance(rate, int) or rate != self.sample_rate:
            raise InputValidationError(
                f"PCM sample_rate {rate!r} does not match sink rate {self.sample_rate}",
                operation="audio_sink.play",
            )
        prio, pol = _coerce_priority(priority), _coerce_policy(policy)
        adapted = adapt_pcm_channels(pcm, channels, self.channels, sample_width=2)
        session_to_abort: Optional[PlaybackSession] = None
        stream_to_finalize: Optional[_Reservation] = None

        with self._cond:
            if self._closed:
                raise AdapterError("AudioSink is closed", operation="audio_sink.play", code="sink_closed")
            if self._faulted:
                raise AdapterError("AudioSink is faulted after unconfirmed playback termination",
                                   operation="audio_sink.play", code="sink_faulted")
            busy = not self._is_idle_locked()
            if busy and pol is FocusPolicy.DROP_IF_BUSY:
                return PlayHandle(accepted=False, priority=prio, status="dropped")
            if not self._enforce_queue_capacity_locked(prio, allow_evict_lower=(pol is FocusPolicy.PREEMPT)):
                return PlayHandle(accepted=False, priority=prio, status="dropped")

            if (pol is FocusPolicy.PREEMPT and self._owner is not None
                    and prio > self._owner.priority):
                session_to_abort, stream_to_finalize = self._request_preempt_locked(preempt=True)

            self._seq += 1
            res_ref: list[_Reservation] = []
            handle = PlayHandle(
                accepted=True, priority=prio, status="queued",
                cancel_cb=lambda: bool(res_ref) and self._cancel_reservation(res_ref[0]),
            )
            res = _Reservation(kind="item", seq=self._seq, priority=prio, pcm=adapted, handle=handle)
            res_ref.append(res)
            self._waiters.append(res)
            self._idle_since = None
            self._cond.notify_all()

        # Perform potentially blocking abort OUTSIDE _cond so focus lock never stalls.
        self._finish_preempt_unlocked(session_to_abort, stream_to_finalize)
        if wait:
            handle.wait(timeout=timeout)
        return handle

    def play_wav(
        self,
        path: str | os.PathLike,
        *,
        priority: AudioPriority = AudioPriority.PROMPT,
        policy: FocusPolicy | str = FocusPolicy.QUEUE,
        wait: bool = False,
        timeout: Optional[float] = None,
    ) -> PlayHandle:
        adapted = load_wav_pcm(path, target_rate=self.sample_rate, target_channels=self.channels)
        return self.play_pcm(
            adapted, channels=self.channels, sample_rate=self.sample_rate,
            priority=priority, policy=policy, wait=wait, timeout=timeout,
        )

    def _claim_stream_reservation(
        self, prio: AudioPriority, pol: FocusPolicy, timeout: float
    ) -> _Reservation:
        deadline = self._clock() + float(timeout)
        session_to_abort: Optional[PlaybackSession] = None
        stream_to_finalize: Optional[_Reservation] = None
        with self._cond:
            if self._closed:
                raise AdapterError("AudioSink is closed", operation="audio_sink.stream.open", code="sink_closed")
            if self._faulted:
                raise AdapterError("AudioSink is faulted after unconfirmed playback termination",
                                   operation="audio_sink.stream.open", code="sink_faulted")
            busy = not self._is_idle_locked()
            if busy:
                if pol is FocusPolicy.DROP_IF_BUSY:
                    raise ResourceBusyError(
                        "speaker is busy; stream request dropped",
                        operation="audio_sink.stream.open", code="audio_busy",
                    )
                if pol is FocusPolicy.PREEMPT:
                    if self._owner is not None and prio > self._owner.priority:
                        session_to_abort, stream_to_finalize = self._request_preempt_locked(preempt=True)
                    elif self._owner is None:
                        pass  # Only lower/other waiters queued; let unified arbiter order us.
                    else:
                        raise ResourceBusyError(
                            "speaker is held by equal or higher priority playback",
                            operation="audio_sink.stream.open", code="audio_busy",
                        )
            self._seq += 1
            res = _Reservation(kind="stream", seq=self._seq, priority=prio)
            self._waiters.append(res)
            self._idle_since = None
            self._cond.notify_all()

        self._finish_preempt_unlocked(session_to_abort, stream_to_finalize)

        with self._cond:
            try:
                while True:
                    if self._closed:
                        raise AdapterError(
                            "AudioSink closed while acquiring stream",
                            operation="audio_sink.stream.open", code="sink_closed",
                        )
                    if self._faulted:
                        raise AdapterError(
                            "AudioSink faulted while acquiring stream",
                            operation="audio_sink.stream.open", code="sink_faulted",
                        )
                    if self._owner is None and self._top_waiter_locked() is res:
                        self._waiters.remove(res)
                        res.state = "opening"
                        self._owner = res
                        self._cond.notify_all()
                        return res
                    remaining = deadline - self._clock()
                    if remaining <= 0:
                        raise ResourceTimeoutError(
                            "timed out waiting for exclusive speaker focus",
                            operation="audio_sink.stream.open",
                        )
                    self._cond.wait(timeout=remaining)
            except BaseException:
                if res in self._waiters:
                    self._waiters.remove(res)
                    if self._is_idle_locked() and self._amp_needs_idle_off:
                        self._idle_since = self._clock()
                    self._cond.notify_all()
                raise

    def open_stream(
        self,
        *,
        priority: AudioPriority = AudioPriority.INTERCOM,
        policy: FocusPolicy | str = FocusPolicy.PREEMPT,
        channels: int = 1,
        sample_rate: Optional[int] = None,
        timeout: float = 5.0,
    ) -> AudioStream:
        """Acquire exclusive focus for streaming playback (e.g. intercom)."""
        rate = self.sample_rate if sample_rate is None else sample_rate
        if isinstance(rate, bool) or not isinstance(rate, int) or rate != self.sample_rate:
            raise InputValidationError(
                f"stream sample_rate {rate!r} does not match sink rate {self.sample_rate}",
                operation="audio_sink.stream.open",
            )
        if isinstance(channels, bool) or not isinstance(channels, int) or channels not in (1, 2):
            raise InputValidationError(f"stream channels must be 1 or 2, got {channels!r}",
                                       operation="audio_sink.stream.open")
        if (isinstance(timeout, bool) or not isinstance(timeout, (int, float))
                or not math.isfinite(timeout) or timeout < 0):
            raise InputValidationError("timeout must be a non-negative finite number",
                                       operation="audio_sink.stream.open")

        prio, pol = _coerce_priority(priority), _coerce_policy(policy)
        owner = self._claim_stream_reservation(prio, pol, timeout)
        stream = AudioStream(self, owner, priority=prio, channels=channels, sample_rate=rate)
        owner.stream = stream
        session: Optional[PlaybackSession] = None
        try:
            self._ensure_amp_on(owner)
            with self._cond:
                if self._closed or owner.preempted or owner.cancelled:
                    raise _PlaybackInterrupted()
            session = self._backend.open_playback(self.device, self.sample_rate, self.channels)
            with self._cond:
                owner.session = session
                if self._closed or owner.preempted or owner.cancelled:
                    raise _PlaybackInterrupted()
                owner.state = "active"
                self._cond.notify_all()
            return stream
        except _PlaybackInterrupted:
            terminated = self._abort_session_unlocked(session)
            with self._cond:
                was_preempted = owner.preempted
                if terminated:
                    self._release_owner_locked(owner)
                else:
                    self._mark_faulted_locked(owner)
            if terminated:
                self._disable_amp_for_shutdown()
            if was_preempted:
                raise ResourceBusyError(
                    "audio stream was preempted while opening",
                    operation="audio_sink.stream.open", code="audio_focus_preempted",
                ) from None
            raise AdapterError(
                "AudioSink closed while opening stream",
                operation="audio_sink.stream.open", code="sink_closed",
            ) from None
        except Exception:
            terminated = self._abort_session_unlocked(session)
            with self._cond:
                if terminated:
                    self._release_owner_locked(owner)
                else:
                    self._mark_faulted_locked(owner)
            if terminated:
                self._disable_amp_for_shutdown()
            raise

    def _close_stream(
        self,
        stream: AudioStream,
        *,
        force_abort: bool,
        wait_writer_timeout: Optional[float] = None,
    ) -> None:
        owner = stream._owner
        with self._cond:
            if stream._closed:
                return
            stream._closed = True
            stream._closing = True
            if owner.state in ("closing", "done", "faulted"):
                return
            owner.state = "closing"
            should_abort = force_abort or owner.preempted or owner.cancelled or self._closed
            session = owner.session

        finish_error: Optional[BaseException] = None
        confirmed_stopped = True
        try:
            if session is not None:
                if should_abort:
                    confirmed_stopped = self._abort_session_unlocked(session)
                else:
                    try:
                        session.finish()
                    except Exception as exc:
                        if not (owner.preempted or owner.cancelled or self._closed):
                            finish_error = exc
                        confirmed_stopped = self._abort_session_unlocked(session)
            if confirmed_stopped and wait_writer_timeout is not None:
                if stream._write_lock.acquire(timeout=wait_writer_timeout):
                    stream._write_lock.release()
                else:
                    confirmed_stopped = False
        finally:
            # Release exclusive focus ONLY after backend drain/abort & writer unwind succeed.
            with self._cond:
                if confirmed_stopped:
                    self._release_owner_locked(owner)
                else:
                    self._mark_faulted_locked(owner)
            if confirmed_stopped:
                self._disable_amp_for_shutdown()

        if finish_error is not None:
            raise finish_error

    def _cancel_reservation(self, res: _Reservation) -> bool:
        session_to_abort: Optional[PlaybackSession] = None
        with self._cond:
            if res in self._waiters:
                self._waiters.remove(res)
                res.cancelled = True
                res.state = "done"
                if res.handle is not None:
                    res.handle._set_status("cancelled", terminal=True)
                if self._is_idle_locked() and self._amp_needs_idle_off:
                    self._idle_since = self._clock()
                self._cond.notify_all()
                return True
            if self._owner is res and res.state in ("opening", "active"):
                res.cancelled = True
                session_to_abort = res.session
                self._cond.notify_all()
                cancelled = True
            else:
                cancelled = False
        self._abort_session_unlocked(session_to_abort)
        return cancelled

    # -- Worker loop --------------------------------------------------------- #
    def _worker_loop(self) -> None:
        while True:
            owner: Optional[_Reservation] = None
            should_auto_off = False
            with self._cond:
                while True:
                    if self._closed:
                        return
                    if self._owner is not None:
                        self._cond.wait()
                        continue
                    top = self._top_waiter_locked()
                    if top is not None:
                        if top.kind == "stream":
                            # Top waiter is a stream; wake it and let it take ownership.
                            self._cond.notify_all()
                            self._cond.wait()
                            continue
                        self._waiters.remove(top)
                        top.state = "opening"
                        self._owner = top
                        self._idle_since = None
                        if top.handle is not None:
                            top.handle._set_status("playing")
                        owner = top
                        break
                    if self.idle_amp_off_sec is not None and self._amp_needs_idle_off:
                        now = self._clock()
                        if self._idle_since is None:
                            self._idle_since = now
                        idle_rem = self.idle_amp_off_sec - (now - self._idle_since)
                        retry_rem = self._amp_retry_after - now
                        wait_for = max(idle_rem, retry_rem)
                        if wait_for <= 0:
                            should_auto_off = True
                            break
                        self._cond.wait(timeout=min(wait_for, 0.05))
                    else:
                        self._cond.wait()

            if should_auto_off:
                self._auto_amp_off_if_idle()
            elif owner is not None:
                self._execute_item(owner)

    def _execute_item(self, owner: _Reservation) -> None:
        session: Optional[PlaybackSession] = None
        error: Optional[BaseException] = None
        confirmed_stopped = True
        try:
            self._ensure_amp_on(owner)
            with self._cond:
                if self._closed or owner.preempted or owner.cancelled:
                    raise _PlaybackInterrupted()
            session = self._backend.open_playback(self.device, self.sample_rate, self.channels)
            with self._cond:
                owner.session = session
                if self._closed or owner.preempted or owner.cancelled:
                    raise _PlaybackInterrupted()
                owner.state = "active"
                self._cond.notify_all()

            view = memoryview(owner.pcm)
            for offset in range(0, len(view), _STREAM_CHUNK_BYTES):
                if self._closed or owner.preempted or owner.cancelled:
                    raise _PlaybackInterrupted()
                session.write(bytes(view[offset:offset + _STREAM_CHUNK_BYTES]))
            if self._closed or owner.preempted or owner.cancelled:
                raise _PlaybackInterrupted()
            with self._cond:
                owner.state = "closing"
            session.finish()
        except _PlaybackInterrupted:
            confirmed_stopped = self._abort_session_unlocked(session)
        except Exception as exc:
            if not (owner.preempted or owner.cancelled or self._closed):
                error = exc
                log.warning("audio playback failed: %s", exc)
            confirmed_stopped = self._abort_session_unlocked(session)
        finally:
            with self._cond:
                status = (
                    "preempted" if owner.preempted else
                    "cancelled" if (owner.cancelled or self._closed) else
                    "failed" if error is not None else "completed"
                )
                if owner.handle is not None:
                    owner.handle._set_status(status, error=error, terminal=True)
                if confirmed_stopped:
                    self._release_owner_locked(owner)
                else:
                    self._mark_faulted_locked(owner)
            if confirmed_stopped:
                self._disable_amp_for_shutdown()

    @property
    def is_busy(self) -> bool:
        with self._cond:
            return not self._is_idle_locked()

    @property
    def faulted(self) -> bool:
        with self._cond:
            return self._faulted

    @property
    def amp_enabled(self) -> Optional[bool]:
        """Cached/last-known PA state (``None`` after stream close; call :meth:`get_amp_enabled` for live hardware state)."""
        with self._cond:
            return self._amp_enabled

    def close(self, *, timeout: float = 5.0) -> None:
        """Stop worker, abort active playback, synchronize with any active stream, and disable PA."""
        if (isinstance(timeout, bool) or not isinstance(timeout, (int, float))
                or not math.isfinite(timeout) or timeout < 0):
            raise InputValidationError(
                "timeout must be a non-negative finite number",
                operation="audio_sink.close",
            )
        deadline = self._clock() + float(timeout)
        session_to_abort: Optional[PlaybackSession] = None
        stream_to_finalize: Optional[_Reservation] = None
        with self._cond:
            if self._shutdown_complete:
                return
            self._closed = True
            session_to_abort, stream_to_finalize = self._request_preempt_locked(preempt=False)
            waiters, self._waiters = list(self._waiters), []
            for queued in waiters:
                queued.cancelled = True
                queued.state = "done"
                if queued.handle is not None:
                    queued.handle._set_status("cancelled", terminal=True)
            self._cond.notify_all()

        # Abort active session outside _cond so blocked writes unblock before waiting.
        self._finish_preempt_unlocked(session_to_abort, stream_to_finalize)

        # Synchronize with externally-owned reservations (e.g. an opening/closing stream).
        with self._cond:
            while self._owner is not None and not self._faulted:
                remaining = deadline - self._clock()
                if remaining <= 0:
                    raise ResourceTimeoutError(
                        "timed out waiting for active audio reservation to finish during close()",
                        operation="audio_sink.close",
                    )
                self._cond.wait(timeout=remaining)

        if self._worker.is_alive() and threading.current_thread() is not self._worker:
            self._worker.join(timeout=max(0.05, deadline - self._clock()))

        amp_cleaned = self._disable_amp_for_shutdown()
        with self._cond:
            if amp_cleaned and not self._worker.is_alive() and self._owner is None:
                self._shutdown_complete = True

    def __enter__(self) -> "AudioSink":
        return self

    def __exit__(self, exc_type, _exc, _tb) -> None:
        try:
            self.close()
        except Exception:
            if exc_type is None:
                raise


class _PlaybackInterrupted(Exception):
    """Internal control-flow signal for preempted/cancelled playback."""


__all__ = [
    "AlsaSubprocessBackend",
    "AlsaSubprocessSession",
    "AudioPriority",
    "AudioSink",
    "AudioStream",
    "DEFAULT_AMP_CONTROL",
    "DEFAULT_MIXER_CARD",
    "DEFAULT_SPEAKER_DEVICE",
    "DEFAULT_VOLUME_CONTROL",
    "DEFAULT_VOLUME_MAX_RAW",
    "FocusPolicy",
    "PlaybackBackend",
    "PlaybackSession",
    "PlayHandle",
    "adapt_pcm_channels",
    "load_wav_pcm",
]
