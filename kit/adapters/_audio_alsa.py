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

from kit.errors import (
    ConfigurationError,
    DeviceControlError,
    InputValidationError,
    TransportError,
)


DEFAULT_SPEAKER_DEVICE = "hw:CARD=rockchiprv1126b,DEV=0"
DEFAULT_MIXER_CARD = "rockchiprv1126b"
DEFAULT_VOLUME_CONTROL = "DAC Digital Volume"
DEFAULT_AMP_CONTROL = "Power Amplifier"

_VOLUME_PCT_RE = re.compile(r"\[(\d{1,3})%\]")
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


def _parse_amixer_volume(output: str, *, card: str, control: str) -> int:
    """Parse playback volume percentage(s) from ``amixer sget`` output.

    Prefers lines tagged ``Playback`` (ignoring ``Capture``-only lines) and
    returns the rounded integer average across playback channels.
    """
    lines_with_pct = [
        line for line in output.splitlines()
        if ":" in line and "[" in line and "%" in line
    ]
    playback_lines = [line for line in lines_with_pct if "playback" in line.lower()]
    if playback_lines:
        selected = playback_lines
    else:
        non_capture = [line for line in lines_with_pct if "capture" not in line.lower()]
        selected = non_capture

    values: list[int] = []
    for line in selected:
        for raw in _VOLUME_PCT_RE.findall(line):
            values.append(int(raw))
    if not values and not lines_with_pct:
        for raw in _VOLUME_PCT_RE.findall(output):
            values.append(int(raw))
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


class AlsaSubprocessBackend(PlaybackBackend):
    """Default Linux ALSA backend using ``aplay`` and ``amixer`` (argv-only)."""

    def __init__(
        self,
        *,
        mixer_card: str = DEFAULT_MIXER_CARD,
        volume_control: str = DEFAULT_VOLUME_CONTROL,
        amp_control: str = DEFAULT_AMP_CONTROL,
        aplay_bin: str = "aplay",
        amixer_bin: str = "amixer",
        cmd_timeout: float = 5.0,
    ) -> None:
        self.mixer_card = _validate_token(mixer_card, "mixer_card", operation="audio_sink.init")
        self.volume_control = _validate_token(volume_control, "volume_control", operation="audio_sink.init")
        self.amp_control = _validate_token(amp_control, "amp_control", operation="audio_sink.init")
        self.aplay_bin = _validate_token(aplay_bin, "aplay_bin", operation="audio_sink.init")
        self.amixer_bin = _validate_token(amixer_bin, "amixer_bin", operation="audio_sink.init")
        self.cmd_timeout = float(cmd_timeout)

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

    def set_volume(self, percent: int) -> None:
        self._run_amixer(["sset", self.volume_control, f"{percent}%"], operation="audio_sink.set_volume")

    def get_volume(self) -> int:
        out = self._run_amixer(["sget", self.volume_control], operation="audio_sink.get_volume")
        return _parse_amixer_volume(out, card=self.mixer_card, control=self.volume_control)

    def set_amp_enabled(self, enabled: bool) -> None:
        self._run_amixer(["sset", self.amp_control, "on" if enabled else "off"], operation="audio_sink.set_amp")
