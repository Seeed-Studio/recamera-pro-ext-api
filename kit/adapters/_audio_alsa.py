"""Internal PCM/WAV conversion helpers and ALSA subprocess playback backend."""
from __future__ import annotations

import array
import os
import re
import signal
import subprocess
import sys
import threading
import time
import wave
from abc import ABC, abstractmethod
from typing import Optional

from kit.errors import (
    ConfigurationError,
    DeviceControlError,
    InputValidationError,
    TransportError,
)


DEFAULT_SPEAKER_DEVICE = "hw:CARD=rockchiprv1126b,DEV=0"
DEFAULT_MIXER_CARD = "rockchiprv1126b"
# Kernel control name is 'DAC Digital Volume', while ALSA simple mixer (sget/sset)
# strips the 'Volume' suffix and exposes 'DAC Digital' (Limits: 0 - 510, where
# 255 [50%] = 0.00 dB and values > 255 enter digital overdrive).
DEFAULT_VOLUME_CONTROL = "DAC Digital"
DEFAULT_VOLUME_MAX_RAW = 255
DEFAULT_AMP_CONTROL = "Power Amplifier"
_UNSET: object = object()

_VOLUME_PCT_RE = re.compile(r"\[(\d{1,3})%\]")
_RAW_LEADING_RE = re.compile(r"^\s*(-?\d+)(?=\s|\[|$)")
_CHAN_BRACKET = r"\[(?:\d{1,3}%|[-+]?\d+(?:\.\d+)?dB|on|off)\]"
_CHAN_BODY = (
    rf"(?:-?\d+(?=\s|\[|$)(?:\s*{_CHAN_BRACKET})*"
    rf"|{_CHAN_BRACKET}(?:\s*{_CHAN_BRACKET})*)"
)
_CH_PLAIN_RE = re.compile(rf"^\s*({_CHAN_BODY})\s*$", re.IGNORECASE)
_CH_PB_RE = re.compile(rf"^\s*Playback\s+({_CHAN_BODY})\s*$", re.IGNORECASE)
_CH_CAP_RE = re.compile(rf"^\s*Capture\s+({_CHAN_BODY})\s*$", re.IGNORECASE)
_CH_PB_CAP_RE = re.compile(
    rf"^\s*Playback\s+({_CHAN_BODY})\s+Capture\s+{_CHAN_BODY}\s*$", re.IGNORECASE
)
_CH_CAP_PB_RE = re.compile(
    rf"^\s*Capture\s+{_CHAN_BODY}\s+Playback\s+({_CHAN_BODY})\s*$", re.IGNORECASE
)
_CH_PLAIN_CAP_RE = re.compile(
    rf"^\s*({_CHAN_BODY})\s+Capture\s+{_CHAN_BODY}\s*$", re.IGNORECASE
)
_LIMITS_GENERIC_RE = re.compile(r"^\s*(-?\d+)\s*-\s*(-?\d+)\s*$")
_LIMITS_PLAYBACK_ONLY_RE = re.compile(r"^\s*Playback\s+(-?\d+)\s*-\s*(-?\d+)\s*$", re.IGNORECASE)
_LIMITS_CAPTURE_ONLY_RE = re.compile(r"^\s*Capture\s+-?\d+\s*-\s*-?\d+\s*$", re.IGNORECASE)
_LIMITS_PB_CAP_RE = re.compile(
    r"^\s*Playback\s+(-?\d+)\s*-\s*(-?\d+)\s+Capture\s+-?\d+\s*-\s*-?\d+\s*$",
    re.IGNORECASE,
)
_LIMITS_CAP_PB_RE = re.compile(
    r"^\s*Capture\s+-?\d+\s*-\s*-?\d+\s+Playback\s+(-?\d+)\s*-\s*(-?\d+)\s*$",
    re.IGNORECASE,
)
_AMP_ENUM_PREFIX_RE = re.compile(r"^\s*Item\d+\b", re.IGNORECASE)
_AMP_ENUM_ITEM_RE = re.compile(r"^\s*Item\d+\s*:\s*'([^']+)'\s*$", re.IGNORECASE)
_AMP_SWITCH_RE = re.compile(r"\[(on|off)\]", re.IGNORECASE)
_HEADER_KEYS = frozenset({
    "capabilities",
    "playback channels",
    "capture channels",
    "limits",
    "items",
})
_MAX_STDERR_BYTES = 4096


def _validate_token(value: str, name: str, *, operation: str) -> str:
    if not isinstance(value, str):
        raise ConfigurationError(f"{name} must be a string", operation=operation, details={name: repr(value)})
    clean = value.strip()
    if not clean or clean.startswith("-") or any(ord(ch) < 32 or ord(ch) == 127 for ch in clean):
        raise ConfigurationError(f"invalid {name}: {value!r}", operation=operation, details={name: repr(value)})
    return clean


def adapt_pcm_channels(
    pcm: bytes,
    src_channels: int,
    dst_channels: int = 2,
    sample_width: int = 2,
) -> bytes:
    """Validate S16_LE PCM bytes and convert between mono (1ch) and stereo (2ch)."""
    if not isinstance(pcm, (bytes, bytearray, memoryview)):
        raise InputValidationError("pcm must be a bytes-like object", operation="audio_sink.adapt")
    if isinstance(sample_width, bool) or not isinstance(sample_width, int) or sample_width != 2:
        raise InputValidationError(
            f"only 16-bit S16_LE (sample_width=2) is supported, got {sample_width!r}",
            operation="audio_sink.adapt",
            details={"sample_width": repr(sample_width)},
        )
    if isinstance(src_channels, bool) or not isinstance(src_channels, int) or src_channels not in (1, 2):
        raise InputValidationError(
            f"src_channels must be 1 or 2, got {src_channels!r}",
            operation="audio_sink.adapt",
            details={"src_channels": repr(src_channels)},
        )
    if isinstance(dst_channels, bool) or not isinstance(dst_channels, int) or dst_channels not in (1, 2):
        raise InputValidationError(
            f"dst_channels must be 1 or 2, got {dst_channels!r}",
            operation="audio_sink.adapt",
            details={"dst_channels": repr(dst_channels)},
        )
    raw = bytes(pcm)
    frame_bytes = src_channels * sample_width
    if len(raw) % frame_bytes != 0:
        raise InputValidationError(
            f"PCM byte length {len(raw)} is not aligned to {src_channels}ch S16_LE",
            operation="audio_sink.adapt",
            details={"length": len(raw), "frame_bytes": frame_bytes},
        )
    if not raw or src_channels == dst_channels:
        return raw

    samples = array.array("h")
    samples.frombytes(raw)
    if sys.byteorder == "big":
        samples.byteswap()
    if src_channels == 1 and dst_channels == 2:
        out = array.array("h", [0]) * (len(samples) * 2)
        out[0::2] = samples
        out[1::2] = samples
    else:
        out = array.array("h", ((samples[i] + samples[i + 1]) // 2 for i in range(0, len(samples), 2)))
    if sys.byteorder == "big":
        out.byteswap()
    return out.tobytes()


def load_wav_pcm(
    path: str | os.PathLike,
    *,
    target_rate: int = 16000,
    target_channels: int = 2,
) -> bytes:
    """Load and validate a PCM WAV file, adapting channels to ``target_channels``."""
    try:
        with wave.open(os.fspath(path), "rb") as wf:
            comptype, sampwidth = wf.getcomptype(), wf.getsampwidth()
            rate, channels = wf.getframerate(), wf.getnchannels()
            nframes = wf.getnframes()
            raw = wf.readframes(nframes)
    except (OSError, wave.Error, EOFError) as exc:
        raise InputValidationError(
            f"could not read WAV file {path!r}: {exc}",
            operation="audio_sink.load_wav",
            details={"path": str(path)},
        ) from exc

    if comptype != "NONE":
        raise InputValidationError(
            f"unsupported WAV compression {comptype!r}; expected uncompressed PCM",
            operation="audio_sink.load_wav",
            details={"path": str(path), "comptype": comptype},
        )
    if sampwidth != 2:
        raise InputValidationError(
            f"unsupported WAV sample width {sampwidth * 8}-bit; expected 16-bit S16_LE",
            operation="audio_sink.load_wav",
            details={"path": str(path), "sampwidth": sampwidth},
        )
    if rate != target_rate:
        raise InputValidationError(
            f"WAV sample rate {rate} Hz does not match sink rate {target_rate} Hz",
            operation="audio_sink.load_wav",
            details={"path": str(path), "rate": rate, "target_rate": target_rate},
        )
    if channels not in (1, 2):
        raise InputValidationError(
            f"unsupported WAV channel count {channels}; expected 1 or 2",
            operation="audio_sink.load_wav",
            details={"path": str(path), "channels": channels},
        )
    expected_bytes = nframes * channels * sampwidth
    if len(raw) != expected_bytes:
        raise InputValidationError(
            f"WAV data truncated: expected {expected_bytes} bytes for {nframes} frames, got {len(raw)}",
            operation="audio_sink.load_wav",
            details={"path": str(path), "expected_bytes": expected_bytes, "actual_bytes": len(raw)},
        )
    return adapt_pcm_channels(raw, channels, target_channels, sample_width=2)


class PlaybackSession(ABC):
    """One active exclusive playback handle on the output backend."""

    @abstractmethod
    def write(self, pcm: bytes) -> None:
        raise NotImplementedError

    @abstractmethod
    def finish(self) -> None:
        raise NotImplementedError

    @abstractmethod
    def abort(self) -> None:
        raise NotImplementedError


class PlaybackBackend(ABC):
    """Injectable speaker & hardware mixer backend."""

    @abstractmethod
    def open_playback(self, device: str, sample_rate: int, channels: int) -> PlaybackSession:
        raise NotImplementedError

    @abstractmethod
    def set_volume(self, percent: int) -> None:
        raise NotImplementedError

    @abstractmethod
    def get_volume(self) -> int:
        raise NotImplementedError

    @abstractmethod
    def set_amp_enabled(self, enabled: bool) -> None:
        raise NotImplementedError

    def get_amp_enabled(self) -> Optional[bool]:
        """Return live PA state when supported by the backend, else ``None``."""
        return None


class AlsaSubprocessSession(PlaybackSession):
    """Raw S16_LE playback session backed by an ``aplay`` subprocess.

    Uses unbuffered stdin (``bufsize=0``) so a concurrent ``abort()`` can
    signal/kill the child immediately without deadlocking on Python's buffered
    writer lock, and drains stderr continuously in a bounded daemon thread so
    verbose ALSA diagnostics can never stall the pipe or hang ``finish()``.
    """

    def __init__(
        self,
        cmd: list[str],
        *,
        terminate_timeout: float = 2.0,
        drain_timeout: float = 5.0,
    ) -> None:
        self._terminate_timeout = max(0.02, float(terminate_timeout))
        self._drain_timeout = max(0.05, float(drain_timeout))
        self._state_lock = threading.Lock()
        self._write_lock = threading.Lock()
        self._aborted = False
        self._closed = False
        self._terminated_event = threading.Event()
        self._terminated_ok: bool | None = None
        self._stderr_buf = bytearray()
        try:
            self._proc = subprocess.Popen(
                cmd, stdin=subprocess.PIPE, stdout=subprocess.DEVNULL,
                stderr=subprocess.PIPE, bufsize=0, shell=False,
            )
        except OSError as exc:
            raise TransportError(f"failed to spawn aplay: {exc}", operation="audio_sink.open") from exc
        try:
            self._stderr_thread = threading.Thread(
                target=self._drain_stderr, name="recamera-aplay-stderr", daemon=True
            )
            self._stderr_thread.start()
        except BaseException:
            self._reap_proc_hard()
            raise

    def _reap_proc_hard(self) -> None:
        proc = self._proc
        if proc.poll() is None:
            try:
                proc.send_signal(signal.SIGTERM)
                proc.wait(timeout=self._terminate_timeout)
            except Exception:
                try:
                    proc.kill()
                    proc.wait(timeout=1.0)
                except Exception:
                    pass
        for pipe in (proc.stdin, proc.stderr):
            if pipe is not None:
                try:
                    pipe.close()
                except OSError:
                    pass

    def _drain_stderr(self) -> None:
        pipe = self._proc.stderr
        if pipe is None:
            return
        try:
            while True:
                chunk = pipe.read(512)
                if not chunk:
                    break
                if len(self._stderr_buf) < _MAX_STDERR_BYTES:
                    self._stderr_buf.extend(chunk[: _MAX_STDERR_BYTES - len(self._stderr_buf)])
        except OSError:
            pass
        finally:
            try:
                pipe.close()
            except OSError:
                pass

    def write(self, pcm: bytes) -> None:
        if not pcm:
            return
        with self._write_lock:
            with self._state_lock:
                if self._aborted or self._closed:
                    return
                stdin = self._proc.stdin
            if stdin is None:
                raise TransportError("aplay stdin is closed", operation="audio_sink.write")
            view = memoryview(pcm)
            offset = 0
            try:
                while offset < len(view):
                    if self._aborted:
                        return
                    written = stdin.write(view[offset:])
                    if not written:
                        raise OSError("short write to aplay stdin")
                    offset += written
            except (OSError, ValueError) as exc:
                if self._aborted:
                    return
                raise TransportError(f"aplay write failed: {exc}", operation="audio_sink.write") from exc

    def _close_stdin(self) -> None:
        stdin = self._proc.stdin
        if stdin is None:
            return
        try:
            stdin.close()
        except OSError:
            pass

    def finish(self) -> None:
        deadline = time.monotonic() + self._drain_timeout
        with self._state_lock:
            if self._closed:
                already_closing = True
            else:
                self._closed = True
                already_closing = False
            proc = self._proc
        if already_closing:
            # Wait for concurrent abort()/finish() to confirm actual child termination.
            remaining = max(0.01, deadline - time.monotonic())
            if not self._terminated_event.wait(timeout=remaining) or self._terminated_ok is not True:
                raise TransportError(
                    "unconfirmed aplay subprocess termination during concurrent finish",
                    operation="audio_sink.finish",
                )
            return

        remaining = max(0.01, deadline - time.monotonic())
        if not self._write_lock.acquire(timeout=remaining):
            self.abort()
            raise TransportError(
                "aplay timed out waiting for stalled write during drain",
                operation="audio_sink.finish",
            )
        try:
            self._close_stdin()
        finally:
            self._write_lock.release()
        remaining = max(0.01, deadline - time.monotonic())
        try:
            rc = proc.wait(timeout=remaining)
        except subprocess.TimeoutExpired as exc:
            self.abort()
            raise TransportError("aplay timed out while draining playback", operation="audio_sink.finish") from exc
        self._terminated_ok = True
        self._terminated_event.set()
        self._stderr_thread.join(timeout=max(0.05, min(0.5, deadline - time.monotonic())))
        if rc != 0 and not self._aborted:
            msg = self._stderr_buf.decode("utf-8", "replace").strip()
            raise TransportError(
                f"aplay exited with status {rc}: {msg or 'playback failed'}",
                operation="audio_sink.finish",
                details={"returncode": rc},
            )

    def abort(self) -> None:
        with self._state_lock:
            self._aborted = True
            self._closed = True
            proc = self._proc
        # Signal and reap the child FIRST so any blocked write() unblocks via
        # EPIPE immediately instead of deadlocking behind stdin.close().
        if proc.poll() is None:
            try:
                proc.send_signal(signal.SIGTERM)
                proc.wait(timeout=self._terminate_timeout)
            except Exception:
                try:
                    proc.kill()
                    proc.wait(timeout=1.0)
                except Exception:
                    pass
        if proc.poll() is None:
            self._terminated_ok = False
            self._terminated_event.set()
            raise TransportError(
                "failed to terminate aplay subprocess within timeout",
                operation="audio_sink.abort",
            )
        self._terminated_ok = True
        self._terminated_event.set()
        if self._write_lock.acquire(timeout=1.0):
            try:
                self._close_stdin()
            finally:
                self._write_lock.release()
        self._stderr_thread.join(timeout=0.2)


def _select_playback_segments(
    output: str, *, card: str, control: str, operation: str
) -> list[str]:
    """Validate complete ALSA channel lines and extract playback segments.

    Each non-header channel body must match one of the supported full-line
    grammars (plain, ``Playback``, ``Capture``, ``Playback ... Capture ...``,
    ``Capture ... Playback ...``, or unlabeled ``<pb> Capture <cap>``).
    Competing prefixes, duplicate labels, missing colons, or malformed tokens
    fail closed with :class:`DeviceControlError`.
    """
    segments: list[str] = []
    for raw_line in output.splitlines():
        stripped = raw_line.strip()
        if not stripped or stripped.lower().startswith("simple mixer control "):
            continue
        if _AMP_ENUM_PREFIX_RE.match(raw_line):
            continue
        if ":" not in raw_line:
            raise DeviceControlError(
                f"malformed amixer channel line: {stripped!r}",
                operation=operation,
                details={"card": card, "control": control},
            )
        head, rest = raw_line.split(":", 1)
        key = head.strip().lower()
        if key in _HEADER_KEYS:
            continue
        if not key:
            raise DeviceControlError(
                f"malformed amixer channel line: {stripped!r}",
                operation=operation,
                details={"card": card, "control": control},
            )
        m_pb = (
            _CH_PB_CAP_RE.match(rest)
            or _CH_CAP_PB_RE.match(rest)
            or _CH_PB_RE.match(rest)
            or _CH_PLAIN_CAP_RE.match(rest)
        )
        if m_pb is not None:
            segments.append(m_pb.group(1))
            continue
        if _CH_CAP_RE.match(rest) is not None:
            continue
        m_plain = _CH_PLAIN_RE.match(rest)
        if m_plain is not None:
            if "capture" in key and "playback" not in key:
                continue
            segments.append(m_plain.group(1))
            continue
        raise DeviceControlError(
            f"malformed amixer channel value: {stripped!r}",
            operation=operation,
            details={"card": card, "control": control},
        )
    return segments


def _parse_amixer_limits(output: str) -> Optional[tuple[int, int]]:
    """Parse playback raw limits ``(lo, hi)`` from ``amixer sget`` strictly.

    Validates the complete ``Limits:`` grammar (generic ``lo - hi``,
    ``Playback lo - hi``, or combined ``Playback`` + ``Capture`` in either order).
    Returns ``None`` if absent, capture-only, ambiguous, or malformed.
    """
    found: Optional[tuple[int, int]] = None
    for line in output.splitlines():
        if ":" not in line:
            continue
        head, rest = line.split(":", 1)
        if head.strip().lower() != "limits":
            continue
        if _LIMITS_CAPTURE_ONLY_RE.match(rest):
            continue
        m = (
            _LIMITS_PLAYBACK_ONLY_RE.match(rest)
            or _LIMITS_PB_CAP_RE.match(rest)
            or _LIMITS_CAP_PB_RE.match(rest)
            or _LIMITS_GENERIC_RE.match(rest)
        )
        if m is None:
            return None
        if found is not None:
            return None
        found = (int(m.group(1)), int(m.group(2)))
    return found


def _percent_to_raw(percent: int, max_raw: int) -> int:
    return (percent * max_raw + 50) // 100


def _raw_to_percent(raw_values: list[int], max_raw: int) -> int:
    """Average individually bounded per-channel levels (0..max_raw) into 0..100."""
    clamped = [min(raw, max_raw) for raw in raw_values]
    denom = max_raw * len(clamped)
    pct = (sum(clamped) * 100 + denom // 2) // denom
    return max(0, min(100, pct))


def _validate_raw_limits(
    limits: tuple[int, int],
    max_raw: int,
    *,
    card: str,
    control: str,
    operation: str,
) -> None:
    lo, hi = limits
    if lo > hi or lo > 0 or max_raw > hi:
        raise DeviceControlError(
            f"configured volume_max_raw={max_raw} is incompatible with mixer limits {lo}..{hi}",
            operation=operation,
            details={
                "card": card,
                "control": control,
                "volume_max_raw": max_raw,
                "limits": [lo, hi],
            },
        )


def _parse_amixer_volume(
    output: str,
    *,
    card: str,
    control: str,
    max_raw: Optional[int] = None,
) -> int:
    """Parse playback volume from ``amixer sget`` output into ``0..100``.

    When ``max_raw`` is set (default ``255`` for RV1126B ``DAC Digital``, where
    ``255`` = ``0.00 dB``), parses raw channel integers, validates them against
    hardware ``Limits`` (if present), clamps each valid channel individually to
    ``0..max_raw``, and averages the bounded per-channel levels into ``0..100``.
    When ``max_raw`` is ``None``, parses ``[N%]`` percentages.
    """
    selected = _select_playback_segments(
        output, card=card, control=control, operation="audio_sink.get_volume"
    )
    if max_raw is not None:
        limits = _parse_amixer_limits(output)
        if limits is None:
            raise DeviceControlError(
                "could not determine physical playback mixer limits",
                operation="audio_sink.get_volume",
                details={"card": card, "control": control},
            )
        _validate_raw_limits(
            limits, max_raw, card=card, control=control, operation="audio_sink.get_volume"
        )
        raw_values: list[int] = []
        for seg in selected:
            m = _RAW_LEADING_RE.match(seg)
            if not m:
                raise DeviceControlError(
                    f"could not parse raw playback volume from amixer channel {seg.strip()!r}",
                    operation="audio_sink.get_volume",
                    details={"card": card, "control": control},
                )
            raw_values.append(int(m.group(1)))
        if not raw_values:
            raise DeviceControlError(
                f"could not parse raw playback volume from amixer output: {output.strip()!r}",
                operation="audio_sink.get_volume",
                details={"card": card, "control": control},
            )
        for raw in raw_values:
            if raw < 0 or not (limits[0] <= raw <= limits[1]):
                raise DeviceControlError(
                    f"amixer reported out-of-range raw volume {raw}",
                    operation="audio_sink.get_volume",
                    details={"card": card, "control": control, "value": raw},
                )
        return _raw_to_percent(raw_values, max_raw)

    values: list[int] = []
    for seg in selected:
        matches = _VOLUME_PCT_RE.findall(seg)
        if len(matches) != 1:
            raise DeviceControlError(
                f"could not parse playback volume percentage from amixer channel {seg.strip()!r}",
                operation="audio_sink.get_volume",
                details={"card": card, "control": control},
            )
        values.append(int(matches[0]))
    if not values:
        raise DeviceControlError(
            f"could not parse playback volume percentage from amixer output: {output.strip()!r}",
            operation="audio_sink.get_volume",
            details={"card": card, "control": control},
        )
    for val in values:
        if not 0 <= val <= 100:
            raise DeviceControlError(
                f"amixer reported out-of-range volume {val}%",
                operation="audio_sink.get_volume",
                details={"value": val},
            )
    return int(round(sum(values) / len(values)))


def _parse_amixer_amp(output: str, *, card: str, control: str) -> bool:
    """Parse amplifier state from ``amixer sget`` (supports enum and pswitch).

    Supports both ALSA ``Capabilities: enum`` (``Item0: 'On'`` / ``Item0: 'Off'``,
    as exposed by reCamera Pro ``Power Amplifier``) and standard ``pswitch``
    (``[on]`` / ``[off]``). Fails closed with :class:`DeviceControlError` on any
    malformed item or channel line.
    """
    enum_states: list[bool] = []
    for line in output.splitlines():
        if not _AMP_ENUM_PREFIX_RE.match(line):
            continue
        m = _AMP_ENUM_ITEM_RE.match(line)
        if not m:
            raise DeviceControlError(
                f"malformed amplifier enum item line: {line.strip()!r}",
                operation="audio_sink.get_amp",
                details={"card": card, "control": control},
            )
        item = m.group(1).strip().lower()
        if item == "on":
            enum_states.append(True)
        elif item == "off":
            enum_states.append(False)
        else:
            raise DeviceControlError(
                f"unsupported amplifier enum value {m.group(1)!r}",
                operation="audio_sink.get_amp",
                details={"card": card, "control": control, "value": m.group(1)},
            )
    is_enum = bool(enum_states) or any(
        ":" in line and (
            (
                line.split(":", 1)[0].strip().lower() == "capabilities"
                and re.search(r"\benum\b", line.split(":", 1)[1], re.IGNORECASE) is not None
            )
            or line.split(":", 1)[0].strip().lower() == "items"
        )
        for line in output.splitlines()
    )
    if is_enum:
        if not enum_states:
            raise DeviceControlError(
                f"enum amplifier control missing selected ItemN value: {output.strip()!r}",
                operation="audio_sink.get_amp",
                details={"card": card, "control": control},
            )
        for raw_line in output.splitlines():
            stripped = raw_line.strip()
            if (not stripped or stripped.lower().startswith("simple mixer control ")
                    or _AMP_ENUM_PREFIX_RE.match(raw_line)):
                continue
            if ":" in raw_line and raw_line.split(":", 1)[0].strip().lower() in _HEADER_KEYS:
                continue
            raise DeviceControlError(
                f"unexpected line in enum amplifier control output: {stripped!r}",
                operation="audio_sink.get_amp",
                details={"card": card, "control": control},
            )
        return any(enum_states)

    channel_segments = _select_playback_segments(
        output, card=card, control=control, operation="audio_sink.get_amp"
    )

    switch_states: list[bool] = []
    for seg in channel_segments:
        tokens = _AMP_SWITCH_RE.findall(seg)
        if len(tokens) != 1:
            raise DeviceControlError(
                f"could not parse unambiguous amplifier switch state from amixer channel {seg.strip()!r}",
                operation="audio_sink.get_amp",
                details={"card": card, "control": control},
            )
        switch_states.append(tokens[0].lower() == "on")
    if switch_states:
        return any(switch_states)

    raise DeviceControlError(
        f"could not parse amplifier state from amixer output: {output.strip()!r}",
        operation="audio_sink.get_amp",
        details={"card": card, "control": control},
    )


def _resolve_volume_max_raw(
    volume_max_raw: object,
    *,
    mixer_card: str,
    volume_control: str,
) -> Optional[int]:
    if volume_max_raw is _UNSET:
        if mixer_card == DEFAULT_MIXER_CARD and volume_control == DEFAULT_VOLUME_CONTROL:
            return DEFAULT_VOLUME_MAX_RAW
        return None
    if volume_max_raw is None:
        return None
    if isinstance(volume_max_raw, bool) or not isinstance(volume_max_raw, int) or volume_max_raw < 100:
        raise ConfigurationError(
            "volume_max_raw must be None or an integer >= 100 for exact 0..100% round-trip mapping",
            operation="audio_sink.init",
            details={"volume_max_raw": repr(volume_max_raw)},
        )
    return volume_max_raw


class AlsaSubprocessBackend(PlaybackBackend):
    """Default Linux ALSA backend using ``aplay`` and ``amixer`` (argv-only)."""

    def __init__(
        self,
        *,
        mixer_card: str = DEFAULT_MIXER_CARD,
        volume_control: str = DEFAULT_VOLUME_CONTROL,
        amp_control: str = DEFAULT_AMP_CONTROL,
        volume_max_raw: Optional[int] = _UNSET,  # type: ignore[assignment]
        aplay_bin: str = "aplay",
        amixer_bin: str = "amixer",
        cmd_timeout: float = 5.0,
    ) -> None:
        self.mixer_card = _validate_token(mixer_card, "mixer_card", operation="audio_sink.init")
        self.volume_control = _validate_token(volume_control, "volume_control", operation="audio_sink.init")
        self.amp_control = _validate_token(amp_control, "amp_control", operation="audio_sink.init")
        self.volume_max_raw = _resolve_volume_max_raw(
            volume_max_raw, mixer_card=self.mixer_card, volume_control=self.volume_control
        )
        self.aplay_bin = _validate_token(aplay_bin, "aplay_bin", operation="audio_sink.init")
        self.amixer_bin = _validate_token(amixer_bin, "amixer_bin", operation="audio_sink.init")
        self.cmd_timeout = float(cmd_timeout)
        self._limits_validated = False

    def open_playback(self, device: str, sample_rate: int, channels: int) -> PlaybackSession:
        cmd = [
            self.aplay_bin, "-q", "-D", device, "-f", "S16_LE",
            "-r", str(sample_rate), "-c", str(channels), "-t", "raw", "-",
        ]
        return AlsaSubprocessSession(cmd)

    def _run_amixer(self, args: list[str], *, operation: str) -> str:
        cmd = [self.amixer_bin, "-c", self.mixer_card, *args]
        try:
            proc = subprocess.run(
                cmd, shell=False, capture_output=True, text=True,
                timeout=self.cmd_timeout, check=False,
            )
        except (OSError, subprocess.TimeoutExpired) as exc:
            raise TransportError(f"amixer command failed: {exc}", operation=operation,
                                 details={"card": self.mixer_card}) from exc
        if proc.returncode != 0:
            err = (proc.stderr or proc.stdout or "").strip()
            raise DeviceControlError(
                f"amixer exited with {proc.returncode}: {err or 'control error'}",
                operation=operation,
                details={"card": self.mixer_card, "returncode": proc.returncode},
            )
        return proc.stdout

    def _ensure_volume_limits_validated(self) -> None:
        if self.volume_max_raw is None or self._limits_validated:
            return
        out = self._run_amixer(["sget", self.volume_control], operation="audio_sink.set_volume")
        limits = _parse_amixer_limits(out)
        if limits is None:
            raise DeviceControlError(
                "could not determine physical playback mixer limits",
                operation="audio_sink.set_volume",
                details={"card": self.mixer_card, "control": self.volume_control},
            )
        _validate_raw_limits(
            limits,
            self.volume_max_raw,
            card=self.mixer_card,
            control=self.volume_control,
            operation="audio_sink.set_volume",
        )
        self._limits_validated = True

    def set_volume(self, percent: int) -> None:
        if isinstance(percent, bool) or not isinstance(percent, int) or not 0 <= percent <= 100:
            raise InputValidationError(
                "volume percent must be an integer in [0, 100]",
                operation="audio_sink.set_volume",
                details={"percent": repr(percent)},
            )
        if self.volume_max_raw is not None:
            self._ensure_volume_limits_validated()
            arg = str(_percent_to_raw(percent, self.volume_max_raw))
        else:
            arg = f"{percent}%"
        try:
            self._run_amixer(["sset", self.volume_control, arg], operation="audio_sink.set_volume")
        except Exception:
            self._limits_validated = False
            raise

    def get_volume(self) -> int:
        try:
            out = self._run_amixer(["sget", self.volume_control], operation="audio_sink.get_volume")
            pct = _parse_amixer_volume(
                out, card=self.mixer_card, control=self.volume_control, max_raw=self.volume_max_raw
            )
        except Exception:
            self._limits_validated = False
            raise
        if self.volume_max_raw is not None:
            self._limits_validated = True
        return pct

    def set_amp_enabled(self, enabled: bool) -> None:
        if not isinstance(enabled, bool):
            raise InputValidationError("enabled must be a bool", operation="audio_sink.set_amp")
        # 'Power Amplifier' on RV1126B is ALSA enum ('Off' / 'On'), which requires
        # exact case; capitalized 'On'/'Off' is also accepted by pswitch controls.
        self._run_amixer(
            ["sset", self.amp_control, "On" if enabled else "Off"],
            operation="audio_sink.set_amp",
        )

    def get_amp_enabled(self) -> bool:
        out = self._run_amixer(["sget", self.amp_control], operation="audio_sink.get_amp")
        return _parse_amixer_amp(out, card=self.mixer_card, control=self.amp_control)
