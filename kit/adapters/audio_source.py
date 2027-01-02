"""
AudioSource adapter for reCamera Pro (Rockchip RV1126B).

L0 adapter layer (see docs/guide/voice-app.md §4/§5/§6, docs/guide/adapter-bootstrap.md §2.3).
The application only ever sees the `AudioSource` ABC + `PcmFrame` (16k mono PCM);
the concrete capture backend is swappable. When the official **R8 clean-PCM
broker** (`/var/run/recamera/audio.sock`, VQE-clean 16k mono) arrives, only a new
AudioSource implementation (`OfficialPcmSource`) is selected by the capability
registry -- no application (KWS / VAD / ASR / state-machine) code changes.

This module is the canonical home of the audio contract: `PcmFrame` and the
`AudioSource` ABC are defined here and re-exported by `official.py` so both the
workaround (`AlsaTakeoverSource`) and the migration stub (`OfficialPcmSource`)
implement the exact same interface.


P0 FEASIBILITY VERDICT (firmware 6.1.157, verified on device root@... 2026-08-09)
================================================================================
The single hardware mic (`/dev/snd/pcmC0D0c`, card0 = rockchip,rv1126b-acodec,
ONE capture subdevice) is **held exclusively** by `rkipc` (pid 939):

    $ arecord -D hw:0,0 -d 2 -f S16_LE -c 2 -r 22050 /tmp/t.wav
    arecord: main:831: audio open error: Device or resource busy   <-- EBUSY
    $ fuser /dev/snd/pcmC0D0c
    939                                                             <-- rkipc

ALSA is NOT configured with a `dsnoop` capture-sharing PCM, and rkipc opens the
raw `hw` device, so no second reader can attach while rkipc holds it.

`rkipc` is a SINGLE process that runs BOTH the camera/encoder/video pipeline AND
audio-in (`RK_MPI_AI`). Its RTSP server (`127.0.0.1:5554/live/*`) publishes a
*combined* stream -- `video H265` + `audio PCMA/22050/2` (the mic, G711A) -- that
`go2rtc` pulls and forwards to the app-market WebRTC viewer (verified live via
`http://127.0.0.1:1984/api/streams`). The rkipc binary itself contains the
string `"/oem/usr/etc/init.d/S50go2rtc restart"` and a `ser_rk_audio_restart`
handler: **changing rkipc's audio configuration cascades a go2rtc restart**,
because the audio RTP track it serves changes.

Consequences (the honest cost of "freeing the mic" today):
  1. There is NO runtime path to release ONLY the mic while leaving the exact
     video stream untouched. Every way to free `pcmC0D0c` either
       (a) sets `[audio.0] enable=0` + audio-deinit -> rkipc restarts go2rtc
           (video *blip* for live viewers) and drops the RTSP audio track, OR
       (b) kills/restarts rkipc -> video goes DOWN entirely.
  2. Taking over the mic also forfeits the hardware VQE (AEC/denoise/AGC in
     librkaudio) -- the app must bring its own software denoise (VOICE_APP §5.2).
  3. The official R8 PCM broker (`/var/run/recamera/audio.sock`) does not exist
     on this firmware, so `OfficialPcmSource` is still a stub.

=> **Mic takeover WITHOUT disturbing video is NOT feasible on 6.1.157.**
   `AlsaTakeoverSource` below is technically correct and *will* capture 16k mono
   PCM the moment the mic is free -- but on shipping firmware the mic is never
   free unless rkipc audio is disabled first, which blips video. Therefore the
   takeover lifecycle here **does NOT auto-disable rkipc audio**; it refuses with
   a clear, actionable error on EBUSY. The clean path is R8 (`OfficialPcmSource`);
   the only workaround that yields the mic is a product decision to accept a
   one-time go2rtc/video blip + permanent loss of the RTSP audio track & VQE
   while the voice app is active (opt-in, see `AlsaTakeoverSource(...,
   release_rkipc_audio=<callback>)`).


Capture backend
---------------
`AlsaTakeoverSource` shells out to `arecord` (already on device; zero extra
Python deps for the primary path) reading `plughw:0,0`, letting the ALSA `plug`
plugin downmix stereo->mono and resample 22050->16000 in-kernel, and streams raw
S16 mono 16k PCM off arecord's stdout in fixed chunks -> `PcmFrame`. A pure-numpy
resample/downmix path (`_downmix_to_mono` / `_resample_linear`) is provided for
the raw-`hw` variant and is unit-testable off-device.
"""
from __future__ import annotations

import array
import math
import os
import select
import shutil
import signal
import subprocess
import sys
import threading
import time
import wave
from abc import ABC, abstractmethod
from dataclasses import dataclass
from typing import Callable, Optional

from kit.diagnostics import get_logger
from kit.errors import (
    CapabilityError,
    ConfigurationError,
    ResourceBusyError,
    TransportError,
)


log = get_logger("adapters.audio")


# --- Contract (canonical; re-exported by official.py) ------------------------ #
@dataclass
class PcmFrame:
    """One chunk of PCM audio (docs/guide/adapter-bootstrap.md §2.3 contract).

    `pcm` is little-endian signed 16-bit samples. For the app-facing contract
    this is always 16 kHz mono, so `len(pcm) // 2` samples == duration * 16000.
    """
    pcm: bytes
    rate: int = 16000
    ch: int = 1
    pts: float = 0.0

    @property
    def n_samples(self) -> int:
        return len(self.pcm) // (2 * self.ch)


class AudioSource(ABC):
    """Abstract PCM producer. Applications depend only on this (16 kHz mono).

    Usage:
        with open_audio_source() as src:
            while True:
                frame = src.read()      # -> PcmFrame | None (None == stream end)
                if frame is None:
                    break
                feed_kws_and_asr(frame.pcm)
    """

    @abstractmethod
    def read(self) -> Optional[PcmFrame]:
        """Return the next PCM chunk, or None at end-of-stream."""
        raise NotImplementedError

    def open(self) -> "AudioSource":  # optional override
        return self

    def close(self) -> None:  # optional override
        pass

    def __enter__(self):
        return self.open()

    def __exit__(self, *exc):
        self.close()


# --- Audio gain / normalization ---------------------------------------------- #
# The RV1126B mic delivered through rkipc's RTSP audio track is very quiet
# (measured RMS ~0.0034 / ~-49 dBFS on a normal-distance speaker -- ~40x below
# the level a sherpa KWS/ASR expects). `RtspAudioSource` is otherwise unity gain,
# so the KeywordSpotter sits right on the edge of triggering and the wake word is
# unreliable. We therefore apply an ffmpeg audio filter that adaptively lifts the
# level before it reaches KWS/ASR.
#
# Default: `loudnorm` (EBU R128 loudness normalization) targeting -16 LUFS. This
# was the empirical winner on-device (2026-08-10) against the weak mic_probe.wav:
# of every candidate (unity, dynaudnorm at several settings, static volume gain),
# loudnorm was the ONLY filter that still fired the "HELLO CAMERA" KeywordSpotter
# at a *stricter* KWS threshold (0.5) -- i.e. it is the only one that buys real
# detection MARGIN, not just a louder waveform. Measured: orig RMS 0.0034/-49dBFS
# -> loudnorm RMS 0.165/-15.7dBFS, peak 0.857 (no clip), 1 true hit / 0 false in
# a 20 s clip. dynaudnorm raised the level (RMS ~0.09) but gave the KWS no more
# confidence than unity at the stress threshold; static `volume` gain clipped.
#
# Trade-off: loudnorm applies more gain (so it lifts the noise floor the most) and
# its single-pass dynamic mode carries a short lookahead (small added latency).
# Both are acceptable for an always-listening wake pipeline, and both are tunable:
# a lower-latency / lower-noise-floor alternative that still normalizes adaptively
# is `dynaudnorm=f=150:g=11:p=0.95:m=50` -- set it via the `audio_filter` config.
#
# Set to "" / "none" / "off" to disable (unity gain, original pre-fix behaviour).
DEFAULT_AUDIO_FILTER = "loudnorm=I=-16:TP=-1.5"

_FILTER_OFF = frozenset({"", "none", "off", "0", "false", "no", "unity", "bypass"})


def _normalize_filter(audio_filter: Optional[str]) -> Optional[str]:
    """Return a usable ffmpeg -af string, or None when normalization is disabled.

    None / a disable-word ("none"/"off"/"") -> None (unity gain). Any other
    string is passed through verbatim as the ffmpeg filtergraph (so an operator
    can drop in `loudnorm=I=-16:TP=-1.5` or tune dynaudnorm params from config).
    """
    if audio_filter is None:
        return None
    s = str(audio_filter).strip()
    if s.lower() in _FILTER_OFF:
        return None
    return s


# --- Errors ------------------------------------------------------------------ #
class AudioDeviceBusy(ResourceBusyError):
    """Raised when the ALSA capture device is held exclusively (rkipc)."""


class AudioDeviceNotFound(CapabilityError):
    """Raised when a requested ALSA PCM (e.g. v1.3.x `ai_asr_vqe`) is absent."""

    default_code = "audio_device_not_found"


# Known v1.3.x firmware VQE/AEC shared ALSA capture PCMs and their native
# channel counts (all 16 kHz / S16_LE). `ai_asr_vqe` is the recommended default
# on v1.3.x firmware for AEC + denoise + AGC voice capture.
VQE_PCM_CHANNELS: dict[str, int] = {
    "ai_asr_vqe": 2,   # mono-duplicated stereo (ch0 == ch1)
    "ai_kws_vqe": 1,   # mono
    "ai_main_vqe": 2,  # stereo / duplicated mono
}
RAW_PCM_DEVICES: frozenset[str] = frozenset({"ai_asr", "ai_kws", "ai_main", "ai_debug"})
DEFAULT_VQE_DEVICE = "ai_asr_vqe"
_MAX_CAPTURE_STDERR_BYTES = 4096


def _extract_s16le_channel(raw: bytes, channels: int, channel_index: int) -> bytes:
    """Extract one channel from interleaved S16_LE PCM without numpy/ffmpeg."""
    if channels <= 1:
        return raw
    frame_bytes = 2 * channels
    if len(raw) % frame_bytes != 0:
        raise ValueError(
            f"PCM buffer length {len(raw)} is not aligned to {channels}-channel S16_LE"
        )
    samples = array.array("h")
    samples.frombytes(raw)
    if sys.byteorder == "big":
        samples.byteswap()
    mono = samples[channel_index::channels]
    if sys.byteorder == "big":
        mono.byteswap()
    return mono.tobytes()


def _validate_alsa_device_name(device: str, *, operation: str = "audio.open") -> str:
    if not isinstance(device, str):
        raise ConfigurationError(
            "ALSA device name must be a string",
            operation=operation,
            details={"device": repr(device)},
        )
    clean = device.strip()
    if (not clean or clean.startswith("-")
            or any(ord(ch) < 32 or ord(ch) == 127 for ch in clean)):
        raise ConfigurationError(
            f"invalid ALSA device name: {device!r}",
            operation=operation,
            details={"device": repr(device)},
        )
    return clean


# --- pure-numpy DSP helpers (raw-hw path; unit-testable off device) ---------- #
def _downmix_to_mono(samples, ch: int):
    """Average interleaved `ch`-channel int16 samples down to mono int16."""
    import numpy as np
    if ch <= 1:
        return samples
    frames = samples.reshape(-1, ch).astype(np.int32)
    mono = (frames.sum(axis=1) // ch).astype(np.int16)
    return mono


def _resample_linear(samples, src_rate: int, dst_rate: int):
    """Linear-interpolation resample of a mono int16 buffer."""
    import numpy as np
    if src_rate == dst_rate or samples.size == 0:
        return samples
    n_src = samples.size
    n_dst = int(round(n_src * dst_rate / src_rate))
    if n_dst <= 0:
        return samples[:0]
    xp = np.arange(n_src, dtype=np.float64)
    x = np.linspace(0.0, n_src - 1, num=n_dst)
    out = np.interp(x, xp, samples.astype(np.float64))
    return np.rint(out).astype(np.int16)


def pcm_stats(pcm: bytes) -> dict:
    """Cheap energy/liveness stats to prove a WAV is real audio, not silence.

    Returns mean, peak, RMS and a crude dBFS. Silence -> rms ~ 0; a real mic in
    a quiet room -> rms typically > ~30 (‑60 dBFS). Used by the on-device
    verification and by callers wanting a sanity gate before ASR.
    """
    import numpy as np
    s = np.frombuffer(pcm, dtype=np.int16).astype(np.float64)
    if s.size == 0:
        return {"samples": 0, "mean": 0.0, "peak": 0, "rms": 0.0, "dbfs": -120.0}
    rms = float(np.sqrt(np.mean(s * s)))
    peak = int(np.max(np.abs(s)))
    dbfs = 20.0 * np.log10(rms / 32768.0) if rms > 0 else -120.0
    return {"samples": int(s.size), "mean": float(s.mean()),
            "peak": peak, "rms": rms, "dbfs": round(dbfs, 1)}


# --- Workaround backend: ALSA takeover via arecord --------------------------- #
class AlsaTakeoverSource(AudioSource):
    """Capture 16 kHz mono PCM from the RV1126B mic via an `arecord` subprocess.

    Primary path (`use_plug=True`, default): reads `plughw:CARD,DEV` asking
    arecord for `-c1 -r16000`; the ALSA `plug` plugin does the stereo->mono
    downmix + 22050->16000 resample, so Python just reads raw S16 mono bytes.

    Raw path (`use_plug=False`): reads native `hw:CARD,DEV` at 22050/2ch and
    downmixes+resamples in numpy (`_downmix_to_mono` + `_resample_linear`).

    IMPORTANT (see module verdict): on firmware 6.1.157 the mic is held by
    rkipc, so `open()` will hit `Device or resource busy`. We do NOT silently
    disable rkipc audio (that blips the live video). If the product explicitly
    accepts that cost, pass `release_rkipc_audio` -- a caller-provided callback
    that frees the mic (e.g. flips `[audio.0] enable=0` and triggers rkipc audio
    re-init) and returns a `restore` callable invoked on `close()`. Absent that
    callback, EBUSY raises `AudioDeviceBusy` with guidance to use R8 instead.
    """

    def __init__(
        self,
        device: str = "hw:0,0",
        *,
        target_rate: int = 16000,
        target_ch: int = 1,
        capture_rate: int = 22050,
        capture_ch: int = 2,
        chunk_ms: int = 100,
        use_plug: bool = True,
        arecord_bin: str = "arecord",
        release_rkipc_audio: Optional[Callable[[], Callable[[], None]]] = None,
    ):
        self.device = device
        self.target_rate = int(target_rate)
        self.target_ch = int(target_ch)
        self.capture_rate = int(capture_rate)
        self.capture_ch = int(capture_ch)
        self.chunk_ms = int(chunk_ms)
        self.use_plug = bool(use_plug)
        self.arecord_bin = arecord_bin or "arecord"
        self._release_cb = release_rkipc_audio
        self._restore_cb: Optional[Callable[[], None]] = None
        self._proc: Optional[subprocess.Popen] = None

        # bytes read per read() call, expressed in the arecord *capture* format
        if self.use_plug:
            self._read_rate, self._read_ch = self.target_rate, self.target_ch
        else:
            self._read_rate, self._read_ch = self.capture_rate, self.capture_ch
        self._chunk_bytes = max(
            2 * self._read_ch,
            int(self._read_rate * self.chunk_ms / 1000) * 2 * self._read_ch,
        )

    # -- command ------------------------------------------------------------- #
    def _dev_arg(self) -> str:
        if not self.use_plug:
            return self.device
        # hw:0,0 -> plughw:0,0 ; leave already-plug/other names as-is
        return "plug" + self.device if self.device.startswith("hw:") else self.device

    def _build_cmd(self) -> list[str]:
        return [self.arecord_bin, "-D", self._dev_arg(),
                "-f", "S16_LE", "-c", str(self._read_ch),
                "-r", str(self._read_rate), "-t", "raw", "-q", "-"]

    # -- lifecycle ----------------------------------------------------------- #
    def open(self) -> "AlsaTakeoverSource":
        if shutil.which(self.arecord_bin) is None:
            raise FileNotFoundError(f"{self.arecord_bin} not found on device")

        # Optional, opt-in: free the mic from rkipc (blips video -- caller owns
        # that decision). Returns a restore callable used on close().
        if self._release_cb is not None:
            self._restore_cb = self._release_cb()

        self._proc = subprocess.Popen(
            self._build_cmd(), stdout=subprocess.PIPE, stderr=subprocess.PIPE,
            bufsize=self._chunk_bytes,
        )
        # Probe one chunk so an exclusive-device (EBUSY) error surfaces here,
        # not silently as an empty stream later.
        first = self._read_exact(self._chunk_bytes)
        if first is None:
            err = b""
            if self._proc and self._proc.stderr:
                try:
                    err = self._proc.stderr.read() or b""
                except Exception:
                    pass
            self.close()
            msg = err.decode(errors="replace").strip()
            if "busy" in msg.lower() or "resource busy" in msg.lower():
                raise AudioDeviceBusy(
                    f"{self._dev_arg()} is held exclusively (rkipc holds "
                    f"/dev/snd/pcmC0D0c on firmware 6.1.157). arecord: {msg}. "
                    "Freeing it requires disabling rkipc audio, which restarts "
                    "go2rtc and blips video -- pass release_rkipc_audio=... to "
                    "opt in, or migrate to the official R8 PCM broker "
                    "(OfficialPcmSource).")
            raise AudioDeviceBusy(f"arecord failed to start on {self._dev_arg()}: {msg}")
        self._pending = first
        return self

    _pending: Optional[bytes] = None

    def _read_exact(self, n: int) -> Optional[bytes]:
        # Snapshot the subprocess: close() runs on the owner's thread while
        # this reader is parked here (that is how a blocked read is cancelled),
        # so re-reading self._proc would race with the attribute being cleared.
        # A source whose owner closes it mid-read must return a clean
        # end-of-stream, never raise out of read().
        proc = self._proc
        if not proc or not proc.stdout:
            return None
        buf = bytearray()
        while len(buf) < n:
            chunk = proc.stdout.read(n - len(buf))
            if not chunk:
                return None
            buf.extend(chunk)
        return bytes(buf)

    def read(self) -> Optional[PcmFrame]:
        if self._pending is not None:
            raw, self._pending = self._pending, None
        else:
            raw = self._read_exact(self._chunk_bytes)
        if raw is None:
            return None
        pts = time.monotonic()

        if self.use_plug:
            # arecord already delivered target_rate/target_ch S16 mono
            return PcmFrame(pcm=raw, rate=self.target_rate, ch=self.target_ch, pts=pts)

        # raw-hw path: downmix + resample in numpy
        import numpy as np
        samples = np.frombuffer(raw, dtype=np.int16)
        mono = _downmix_to_mono(samples, self._read_ch)
        out = _resample_linear(mono, self.capture_rate, self.target_rate)
        return PcmFrame(pcm=out.tobytes(), rate=self.target_rate,
                        ch=self.target_ch, pts=pts)

    def close(self) -> None:
        proc, self._proc = self._proc, None
        if proc and proc.poll() is None:
            try:
                proc.send_signal(signal.SIGTERM)
                proc.wait(timeout=3)
            except Exception:
                try:
                    proc.kill()
                except Exception:
                    pass
        # restore rkipc audio if we ever took it over
        if self._restore_cb is not None:
            try:
                self._restore_cb()
            finally:
                self._restore_cb = None


# --- Workaround backend: RTSP audio-track demux via ffmpeg ------------------- #
class RtspAudioSource(AudioSource):
    """Capture 16 kHz mono PCM by demuxing the audio track from rkipc's combined
    RTSP stream -- WITHOUT touching the mic, the video, or /dev/snd.

    rkipc publishes video+audio on `rtsp://admin:admin@127.0.0.1:5554/live/1`
    (the mic, G711A/PCMA @ 22050/2). We pull that stream over TCP, drop video
    (`-vn`) and let ffmpeg decode+downmix+resample the audio track to raw S16LE
    16k mono on stdout, streamed off in fixed chunks -> `PcmFrame`.

    This is the DEFAULT audio source on firmware 6.1.157 (verified feasible
    2026-08-09): it needs no mic takeover (which would blip video, see
    AlsaTakeoverSource) and no extra Python deps (ffmpeg already on device).
    Trade-off: the mic still runs through rkipc's hardware VQE and the audio is
    whatever rkipc encodes (22050 PCMA upstream). `AlsaTakeoverSource` remains
    the mic-takeover fallback for when direct capture is explicitly wanted.
    """

    def __init__(
        self,
        url: str = "rtsp://admin:admin@127.0.0.1:5554/live/1",
        *,
        target_rate: int = 16000,
        target_ch: int = 1,
        chunk_ms: int = 100,
        rtsp_transport: str = "tcp",
        ffmpeg_bin: str = "ffmpeg",
        audio_filter: Optional[str] = DEFAULT_AUDIO_FILTER,
    ):
        self.url = url
        self.target_rate = int(target_rate)
        self.target_ch = int(target_ch)
        self.chunk_ms = int(chunk_ms)
        self.rtsp_transport = rtsp_transport
        self.ffmpeg_bin = ffmpeg_bin or "ffmpeg"
        # Adaptive gain/normalization filter (see DEFAULT_AUDIO_FILTER above).
        # None when disabled -> unity gain (original behaviour).
        self.audio_filter = _normalize_filter(audio_filter)
        self._proc: Optional[subprocess.Popen] = None
        self._pending: Optional[bytes] = None
        self._chunk_bytes = max(
            2 * self.target_ch,
            int(self.target_rate * self.chunk_ms / 1000) * 2 * self.target_ch,
        )

    def _build_cmd(self) -> list[str]:
        cmd = [self.ffmpeg_bin, "-loglevel", "error", "-nostdin",
               "-rtsp_transport", self.rtsp_transport, "-i", self.url,
               "-vn"]
        # Adaptive gain BEFORE downmix/resample so KWS/ASR get a normal level.
        if self.audio_filter:
            cmd += ["-af", self.audio_filter]
        cmd += ["-ac", str(self.target_ch), "-ar", str(self.target_rate),
                "-f", "s16le", "-"]
        return cmd

    def open(self) -> "RtspAudioSource":
        if shutil.which(self.ffmpeg_bin) is None:
            raise FileNotFoundError(f"{self.ffmpeg_bin} not found on device")
        self._proc = subprocess.Popen(
            self._build_cmd(), stdout=subprocess.PIPE, stderr=subprocess.PIPE,
            bufsize=self._chunk_bytes,
        )
        # Probe one chunk so a connect/negotiation failure surfaces at open()
        # rather than as a silent empty stream. RTSP + decode startup can take a
        # moment, so a short read here just means "not yet"; a dead pipe means
        # ffmpeg exited (bad URL / no audio track).
        first = self._read_exact(self._chunk_bytes)
        if first is None:
            err = b""
            if self._proc and self._proc.stderr:
                try:
                    err = self._proc.stderr.read() or b""
                except Exception:
                    pass
            self.close()
            msg = err.decode(errors="replace").strip()
            raise RuntimeError(
                f"ffmpeg produced no audio from {self.url}: {msg or 'stream ended'}")
        self._pending = first
        return self

    def _read_exact(self, n: int) -> Optional[bytes]:
        # Snapshot the subprocess: close() runs on the owner's thread while
        # this reader is parked here (that is how a blocked read is cancelled),
        # so re-reading self._proc would race with the attribute being cleared.
        # A source whose owner closes it mid-read must return a clean
        # end-of-stream, never raise out of read().
        proc = self._proc
        if not proc or not proc.stdout:
            return None
        buf = bytearray()
        while len(buf) < n:
            chunk = proc.stdout.read(n - len(buf))
            if not chunk:
                return None
            buf.extend(chunk)
        return bytes(buf)

    def read(self) -> Optional[PcmFrame]:
        if self._pending is not None:
            raw, self._pending = self._pending, None
        else:
            raw = self._read_exact(self._chunk_bytes)
        if raw is None:
            return None
        return PcmFrame(pcm=raw, rate=self.target_rate, ch=self.target_ch,
                        pts=time.monotonic())

    def close(self) -> None:
        proc, self._proc = self._proc, None
        if proc and proc.poll() is None:
            try:
                proc.send_signal(signal.SIGTERM)
                proc.wait(timeout=3)
            except Exception:
                try:
                    proc.kill()
                except Exception:
                    pass


# --- Official path: ALSA `ai_asr` shared-capture PCM ------------------------- #
class AiAsrAudioSource(AudioSource):
    """Capture 16 kHz mono PCM from the firmware's reserved ALSA `ai_asr` PCM.

    THIS IS THE OFFICIAL, RECOMMENDED audio path on reCamera Pro (RV1126B) --
    see docs/guide/audio-pcm.md (authoritative, derived from the firmware's
    /etc/asound.conf). It supersedes both workarounds (`RtspAudioSource`,
    `AlsaTakeoverSource`) because it is clean and non-invasive:

      * The mic hardware (`hw:0,0`) is shared across processes via an ALSA
        `dsnoop` plugin. The firmware pre-declares four named capture PCMs that
        all read the SAME 6ch/16k dsnoop stream through their own cursor:
            ai_main  -> held by rkipc (camera+encoder+audio main program)
            ai_kws   -> held by the official keyword-detection service
            ai_asr   -> RESERVED for third-party ASR/audio apps  <-- we use this
            ai_debug -> reserved for debug recording
        Because dsnoop shares a ring buffer, `ai_asr` does NOT conflict with and
        does NOT need to stop rkipc: no mic takeover, no `Device or resource
        busy`, video and the RTSP audio track are untouched (unlike
        AlsaTakeoverSource, which fights rkipc for `hw:0,0`).

      * Hardware side is fixed at 16 kHz / S16_LE (dsnoop slave). Any higher
        `-r` would only trigger a software resample of the same 16 kHz source --
        so we always request exactly 16000 (no extra CPU, no extra information).

    Channel layout (asound.conf `ai_2mic_2ref` route -> 4 output channels):
        ch0 = Mic 1        ch1 = Mic 2
        ch2 = Reference    ch3 = Reference (fill)
    The reference channels (ch2/ch3) are the AEC playback-loopback reference,
    carried IN the same stream -- reserved here for a FUTURE software AEC
    (speexdsp / WebRTC AEC: feed ch0 as near-end, ch2 as far-end reference).
    We do NOT use them for the ASR feed.

    IMPORTANT -- NO VQE: `ai_asr` delivers the RAW microphone signal. rkipc's
    hardware VQE (AEC / ANS / AGC in librkaudio) runs inside its own RK_MPI_AI
    path and does NOT reach the dsnoop taps. Any denoise / AEC / AGC is the
    app's responsibility (the loudnorm gain below is our only current step).

    PERMISSIONS -- needs root or the `audio` group: dsnoop's IPC key is 0666,
    but every client still opens `/dev/snd/pcmC0D0c` + `/dev/snd/controlC0`,
    which are `root:audio 0660`. An SSH `admin` user (not in `audio`) fails with
    `Cannot get card index` / `audio open error`. This is satisfied in the real
    deployment: appmgr launches extension processes as root. Off-device / as a
    non-audio user, `open()` surfaces a clear, actionable error.

    Channel-selection policy (default `capture_ch=4`, `mic_channel=0`):
        We capture the NATIVE 4 channels and deterministically select Mic 1
        (hw ch0) with ffmpeg `pan=mono|c0=c0`. This is the robust path: the
        plug layer's own N->1 downmix behaviour is NOT verified in the firmware
        docs (it might average in the near-silent reference channels, halving
        mic energy). Set `capture_ch=1` to instead let the ALSA plug layer do
        the downmix (documented but unverified) and skip ffmpeg's pan.

    GAIN -- loudnorm preserved from RtspAudioSource: the RV1126B mic is very
    quiet (~-49 dBFS raw; see DEFAULT_AUDIO_FILTER above). Wake-word detection
    empirically depends on lifting the level -- `loudnorm=I=-16:TP=-1.5` was the
    only filter that still fired the KeywordSpotter at a stricter threshold. We
    therefore run the identical ffmpeg loudnorm here (arecord | ffmpeg) so the
    downstream KWS / VAD / ASR see the SAME normalized 16k-mono frames as the
    RTSP path -- migrating the source is invisible to the pipeline. Set
    `audio_filter` to ""/"none" for unity gain.

    Pipeline:
        arecord -D ai_asr -f S16_LE -r 16000 -c <capture_ch> -t raw -q -
          | ffmpeg -f s16le -ar 16000 -ac <capture_ch> -i -
                   -af "pan=mono|c0=c<mic>,loudnorm=I=-16:TP=-1.5"
                   -ac 1 -ar 16000 -f s16le -
    When no ffmpeg processing is needed (`capture_ch==1` AND filter disabled),
    arecord already yields 16k mono and is read directly with no ffmpeg hop.

    ON-DEVICE VERIFICATION TODO (blocked off-device / as non-audio user):
      1. Run as root (or add the run user to the `audio` group).
      2. Prove the tap is live & non-silent:
           arecord -D ai_asr -f S16_LE -r 16000 -c 4 -d 5 /tmp/ai_asr.wav
         then check ch0 RMS with pcm_stats() (> ~30 / > -60 dBFS = real audio).
      3. Confirm it does NOT disturb rkipc (video + RTSP audio keep running;
         no EBUSY -- dsnoop shared).
      4. End-to-end: run the voice app on `audio_source=ai_asr`, speak the wake
         word, confirm idle -> listening -> transcribing (loudnorm gives the KWS
         the same margin it had on the RTSP path).
      5. (Future AEC) Capture 4ch while the speaker plays; verify ch2/ch3 carry
         the playback reference (non-zero during playback) before wiring AEC.
    """

    def __init__(
        self,
        device: str = "ai_asr",
        *,
        target_rate: int = 16000,
        target_ch: int = 1,
        capture_rate: int = 16000,   # dsnoop slave is fixed 16k; do NOT raise
        capture_ch: int = 4,         # native 4ch (ch0=Mic1..ch3=Ref); select ch0
        mic_channel: int = 0,        # hw ch0 = Mic 1 -> the ASR feed
        chunk_ms: int = 100,
        arecord_bin: str = "arecord",
        ffmpeg_bin: str = "ffmpeg",
        audio_filter: Optional[str] = DEFAULT_AUDIO_FILTER,
    ):
        self.device = device
        self.target_rate = int(target_rate)
        self.target_ch = int(target_ch)
        self.capture_rate = int(capture_rate)
        self.capture_ch = int(capture_ch)
        self.mic_channel = int(mic_channel)
        self.chunk_ms = int(chunk_ms)
        self.arecord_bin = arecord_bin or "arecord"
        self.ffmpeg_bin = ffmpeg_bin or "ffmpeg"
        # loudnorm (or operator override); None -> unity gain. Same knob/semantics
        # as RtspAudioSource so the two sources are interchangeable.
        self.audio_filter = _normalize_filter(audio_filter)
        self._arecord: Optional[subprocess.Popen] = None
        self._ffmpeg: Optional[subprocess.Popen] = None
        self._proc: Optional[subprocess.Popen] = None   # the process we read from
        self._pending: Optional[bytes] = None
        # We always read the app-facing target format off the tail of the pipe.
        self._chunk_bytes = max(
            2 * self.target_ch,
            int(self.target_rate * self.chunk_ms / 1000) * 2 * self.target_ch,
        )

    @classmethod
    def from_vqe(
        cls,
        device: str = DEFAULT_VQE_DEVICE,
        **kwargs,
    ) -> "AiVqeAudioSource":
        """Create a v1.3.x VQE/AEC shared-capture source (recommended: `ai_asr_vqe`)."""
        return AiVqeAudioSource(device=device, **kwargs)

    # -- command assembly ---------------------------------------------------- #
    def _needs_ffmpeg(self) -> bool:
        """ffmpeg is needed to pick a single hw channel (pan) or to apply gain.

        The one case we can skip it: arecord already delivers mono (capture_ch
        == target_ch == 1) and no gain filter is requested -> read arecord raw.
        """
        multichannel = self.capture_ch > 1 or self.target_ch != 1
        return bool(multichannel or self.audio_filter)

    def _arecord_cmd(self) -> list[str]:
        return [self.arecord_bin, "-D", self.device, "-f", "S16_LE",
                "-r", str(self.capture_rate), "-c", str(self.capture_ch),
                "-t", "raw", "-q", "-"]

    def _ffmpeg_filtergraph(self) -> str:
        parts = []
        # Deterministic Mic 1 (hw ch0) selection when we captured >1 channel.
        # `pan=mono|c0=c<mic>` copies exactly one input channel to the mono out
        # (NOT an average across channels -> reference channels never dilute it).
        if self.capture_ch > 1:
            parts.append(f"pan=mono|c0=c{self.mic_channel}")
        if self.audio_filter:
            parts.append(self.audio_filter)
        return ",".join(parts)

    def _ffmpeg_cmd(self) -> list[str]:
        cmd = [self.ffmpeg_bin, "-loglevel", "error", "-nostdin",
               "-f", "s16le", "-ar", str(self.capture_rate),
               "-ac", str(self.capture_ch), "-i", "-"]
        fg = self._ffmpeg_filtergraph()
        if fg:
            cmd += ["-af", fg]
        cmd += ["-ac", str(self.target_ch), "-ar", str(self.target_rate),
                "-f", "s16le", "-"]
        return cmd

    # -- lifecycle ----------------------------------------------------------- #
    def open(self) -> "AiAsrAudioSource":
        if shutil.which(self.arecord_bin) is None:
            raise FileNotFoundError(f"{self.arecord_bin} not found on device")

        use_ffmpeg = self._needs_ffmpeg()
        if use_ffmpeg and shutil.which(self.ffmpeg_bin) is None:
            raise FileNotFoundError(f"{self.ffmpeg_bin} not found on device")

        self._arecord = subprocess.Popen(
            self._arecord_cmd(), stdout=subprocess.PIPE, stderr=subprocess.PIPE,
            bufsize=self._chunk_bytes,
        )
        if use_ffmpeg:
            self._ffmpeg = subprocess.Popen(
                self._ffmpeg_cmd(), stdin=self._arecord.stdout,
                stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                bufsize=self._chunk_bytes,
            )
            # Let arecord get SIGPIPE if ffmpeg dies (parent keeps its own ref).
            if self._arecord.stdout:
                self._arecord.stdout.close()
            self._proc = self._ffmpeg
        else:
            self._proc = self._arecord

        # Probe one chunk so an arecord permission/EBUSY error (or a bad
        # filtergraph) surfaces at open(), not as a silent empty stream later.
        first = self._read_exact(self._chunk_bytes)
        if first is None:
            msg = self._drain_errors()
            self.close()
            low = msg.lower()
            if ("card index" in low or "no such" in low or "permission" in low
                    or "audio open error" in low):
                raise AudioDeviceBusy(
                    f"arecord could not open ALSA '{self.device}': {msg}. "
                    "ai_asr is a shared dsnoop PCM (it does NOT go busy), so this "
                    "is almost always a PERMISSION problem: /dev/snd is "
                    "root:audio 0660. Run as root or add the user to the 'audio' "
                    "group (appmgr launches extensions as root, which satisfies "
                    "this). See docs/guide/audio-pcm.md.")
            raise RuntimeError(
                f"ai_asr capture produced no audio from '{self.device}': "
                f"{msg or 'stream ended'}")
        self._pending = first
        return self

    def _drain_errors(self) -> str:
        """Collect stderr from both stages (arecord perms, ffmpeg filtergraph)."""
        out = []
        for name, proc in (("arecord", self._arecord), ("ffmpeg", self._ffmpeg)):
            if proc and proc.stderr:
                try:
                    e = proc.stderr.read() or b""
                except Exception:
                    e = b""
                if e:
                    out.append(f"[{name}] {e.decode(errors='replace').strip()}")
        return " ".join(out)

    def _read_exact(self, n: int) -> Optional[bytes]:
        # Snapshot the subprocess: close() runs on the owner's thread while
        # this reader is parked here (that is how a blocked read is cancelled),
        # so re-reading self._proc would race with the attribute being cleared.
        # A source whose owner closes it mid-read must return a clean
        # end-of-stream, never raise out of read().
        proc = self._proc
        if not proc or not proc.stdout:
            return None
        buf = bytearray()
        while len(buf) < n:
            try:
                chunk = proc.stdout.read(n - len(buf))
            except (ValueError, OSError):
                if self._proc is not proc:
                    return None
                raise
            if not chunk:
                return None
            buf.extend(chunk)
        return bytes(buf)

    def read(self) -> Optional[PcmFrame]:
        if self._pending is not None:
            raw, self._pending = self._pending, None
        else:
            raw = self._read_exact(self._chunk_bytes)
        if raw is None:
            return None
        return PcmFrame(pcm=raw, rate=self.target_rate, ch=self.target_ch,
                        pts=time.monotonic())

    def close(self) -> None:
        # Clear _proc FIRST so a concurrent reader in _read_exact treats any
        # closed-stream error as a clean owner-initiated EOF.
        self._proc = None
        self._pending = None
        # Terminate ffmpeg first (downstream), then arecord (upstream source).
        for attr in ("_ffmpeg", "_arecord"):
            proc = getattr(self, attr, None)
            setattr(self, attr, None)
            if proc is None:
                continue
            if proc.poll() is None:
                try:
                    proc.send_signal(signal.SIGTERM)
                    proc.wait(timeout=3)
                except Exception:
                    try:
                        proc.kill()
                        proc.wait(timeout=1)
                    except Exception:
                        pass
            for stream in (getattr(proc, "stdin", None), getattr(proc, "stdout", None),
                           getattr(proc, "stderr", None)):
                if stream is not None:
                    try:
                        stream.close()
                    except OSError:
                        pass


# --- Official v1.3.x path: ALSA VQE/AEC shared-capture PCM ------------------- #
class AiVqeAudioSource(AiAsrAudioSource):
    """Capture clean 16 kHz / S16_LE / mono PCM from firmware v1.3.x VQE/AEC PCMs.

    Recommended on v1.3.x+ firmware: use ``device="ai_asr_vqe"`` (default),
    which delivers hardware/firmware VQE + AEC audio shared via ALSA without
    disturbing ``rkipc``.  Also supports ``"ai_kws_vqe"`` (1ch mono) and
    ``"ai_main_vqe"`` (2ch).

    Channel & gain handling:
      * ``ai_asr_vqe`` / ``ai_main_vqe`` produce 2ch mono-duplicated stereo
        (16 kHz / S16_LE); ``ai_kws_vqe`` produces 1ch mono (16 kHz / S16_LE).
      * ``audio_filter`` defaults to ``None`` (disabled) so ``loudnorm`` or
        extra filters do not distort AEC convergence or speech dynamics.
        Callers may still pass an explicit ``audio_filter`` string if desired.
      * When ``audio_filter`` is ``None`` and sample rate/channel target is
        16 kHz mono, channel extraction runs directly in stdlib Python with no
        ``ffmpeg`` subprocess overhead.

    Fallback safety (fail-closed by default):
      * On older firmware that does not define ``ai_asr_vqe`` (``Unknown PCM``),
        ``open()`` raises :class:`AudioDeviceNotFound` rather than silently
        passing un-cancelled raw audio as VQE/AEC.
      * Only when ``fallback_raw=True`` is explicitly passed does ``open()``
        fall back to raw ``ai_asr`` (logging a clear ``WARNING`` and setting
        ``using_vqe = False``).  Permission errors on ``/dev/snd`` never fall
        back silently.
    """

    @staticmethod
    def _validate_vqe_args(
        device: str,
        raw_fallback_device: str,
        fallback_raw: bool,
        capture_ch: Optional[int],
        mic_channel: int,
        target_rate: int,
        target_ch: int,
        capture_rate: int,
        chunk_ms: int,
        raw_fallback_ch: int,
        raw_fallback_mic_channel: int,
    ) -> tuple[str, str, int]:
        clean_device = _validate_alsa_device_name(device, operation="audio.vqe.init")
        clean_raw = _validate_alsa_device_name(raw_fallback_device, operation="audio.vqe.init")
        if clean_device in RAW_PCM_DEVICES:
            raise ConfigurationError(
                f"{clean_device!r} is a raw non-VQE ALSA PCM and cannot be configured "
                f"as a primary VQE/AEC device; use AiAsrAudioSource({clean_device!r}) "
                f"or pass a VQE PCM ({sorted(VQE_PCM_CHANNELS)})",
                operation="audio.vqe.init",
                details={"device": clean_device, "raw_devices": sorted(RAW_PCM_DEVICES)},
            )
        if not isinstance(fallback_raw, bool):
            raise ConfigurationError("fallback_raw must be a bool", operation="audio.vqe.init")
        if capture_ch is None:
            resolved_ch = VQE_PCM_CHANNELS.get(clean_device)
            if resolved_ch is None:
                raise ConfigurationError(
                    f"unknown VQE ALSA PCM {clean_device!r}; pass one of "
                    f"{sorted(VQE_PCM_CHANNELS)} or specify capture_ch explicitly",
                    operation="audio.vqe.init",
                    details={"device": clean_device, "known_vqe_devices": sorted(VQE_PCM_CHANNELS)},
                )
        else:
            if isinstance(capture_ch, bool) or not isinstance(capture_ch, int) or capture_ch < 1:
                raise ConfigurationError("capture_ch must be a positive integer", operation="audio.vqe.init")
            resolved_ch = capture_ch
        for name, val in (("target_rate", target_rate), ("target_ch", target_ch),
                          ("capture_rate", capture_rate), ("chunk_ms", chunk_ms),
                          ("raw_fallback_ch", raw_fallback_ch)):
            if isinstance(val, bool) or not isinstance(val, int) or val < 1:
                raise ConfigurationError(f"{name} must be a positive integer", operation="audio.vqe.init")
        if isinstance(mic_channel, bool) or not isinstance(mic_channel, int) or not 0 <= mic_channel < resolved_ch:
            raise ConfigurationError(f"mic_channel must be in [0, {resolved_ch})", operation="audio.vqe.init")
        if (isinstance(raw_fallback_mic_channel, bool) or not isinstance(raw_fallback_mic_channel, int)
                or not 0 <= raw_fallback_mic_channel < raw_fallback_ch):
            raise ConfigurationError(f"raw_fallback_mic_channel must be in [0, {raw_fallback_ch})",
                                     operation="audio.vqe.init")
        return clean_device, clean_raw, resolved_ch

    def __init__(
        self,
        device: str = DEFAULT_VQE_DEVICE,
        *,
        target_rate: int = 16000,
        target_ch: int = 1,
        capture_rate: int = 16000,
        capture_ch: Optional[int] = None,
        mic_channel: int = 0,
        chunk_ms: int = 100,
        arecord_bin: str = "arecord",
        ffmpeg_bin: str = "ffmpeg",
        audio_filter: Optional[str] = None,
        fallback_raw: bool = False,
        raw_fallback_device: str = "ai_asr",
        raw_fallback_ch: int = 4,
        raw_fallback_mic_channel: int = 0,
        raw_fallback_audio_filter: Optional[str] = None,
        open_timeout: float = 5.0,
    ):
        clean_device, clean_raw_device, resolved_ch = self._validate_vqe_args(
            device, raw_fallback_device, fallback_raw, capture_ch, mic_channel,
            target_rate, target_ch, capture_rate, chunk_ms,
            raw_fallback_ch, raw_fallback_mic_channel,
        )
        if (isinstance(open_timeout, bool) or not isinstance(open_timeout, (int, float))
                or not math.isfinite(open_timeout) or open_timeout <= 0):
            raise ConfigurationError("open_timeout must be a positive finite number",
                                     operation="audio.vqe.init")
        super().__init__(
            device=clean_device, target_rate=target_rate, target_ch=target_ch,
            capture_rate=capture_rate, capture_ch=resolved_ch, mic_channel=mic_channel,
            chunk_ms=chunk_ms, arecord_bin=arecord_bin, ffmpeg_bin=ffmpeg_bin,
            audio_filter=audio_filter,
        )
        self.fallback_raw = fallback_raw
        self.raw_fallback_device = clean_raw_device
        self.raw_fallback_ch = raw_fallback_ch
        self.raw_fallback_mic_channel = raw_fallback_mic_channel
        self.raw_fallback_audio_filter = _normalize_filter(raw_fallback_audio_filter)
        self.open_timeout = float(open_timeout)
        self._active_device = self.device
        self._active_capture_ch = self.capture_ch
        self._active_mic_channel = self.mic_channel
        self._active_audio_filter = self.audio_filter
        self._using_vqe = False
        self._stderr_buffers: dict[str, bytearray] = {}
        self._stderr_threads: list[threading.Thread] = []

    @property
    def active_device(self) -> str:
        """The ALSA PCM currently configured/open (requested VQE or raw fallback)."""
        return self._active_device

    @property
    def using_vqe(self) -> bool:
        """True while an enhanced VQE PCM is actively open (False on raw fallback, EOF, or closed).

        Note: known firmware VQE PCMs are listed in :data:`VQE_PCM_CHANNELS`;
        custom PCM names supplied with an explicit ``capture_ch`` are trusted
        per caller declaration (known raw PCMs in :data:`RAW_PCM_DEVICES` are
        always rejected).
        """
        return self._using_vqe

    def _needs_ffmpeg(self) -> bool:
        """Avoid ffmpeg unless an explicit filter or rate/channel conversion needs it."""
        return bool(
            self._active_audio_filter
            or self.capture_rate != self.target_rate
            or self.target_ch != 1
        )

    def _read_chunk_bytes(self) -> int:
        if self._needs_ffmpeg():
            return self._chunk_bytes
        return max(
            2 * self._active_capture_ch,
            int(self.capture_rate * self.chunk_ms / 1000) * 2 * self._active_capture_ch,
        )

    def _arecord_cmd(self) -> list[str]:
        return [
            self.arecord_bin, "-D", self._active_device, "-f", "S16_LE",
            "-r", str(self.capture_rate), "-c", str(self._active_capture_ch),
            "-t", "raw", "-q", "-",
        ]

    def _ffmpeg_filtergraph(self) -> str:
        parts = []
        if self._active_capture_ch > 1:
            parts.append(f"pan=mono|c0=c{self._active_mic_channel}")
        if self._active_audio_filter:
            parts.append(self._active_audio_filter)
        return ",".join(parts)

    def _ffmpeg_cmd(self) -> list[str]:
        cmd = [
            self.ffmpeg_bin, "-loglevel", "error", "-nostdin",
            "-f", "s16le", "-ar", str(self.capture_rate),
            "-ac", str(self._active_capture_ch), "-i", "-",
        ]
        fg = self._ffmpeg_filtergraph()
        if fg:
            cmd += ["-af", fg]
        cmd += [
            "-ac", str(self.target_ch), "-ar", str(self.target_rate),
            "-f", "s16le", "-",
        ]
        return cmd

    @staticmethod
    def _is_permission_or_busy_error(msg: str) -> bool:
        low = msg.lower()
        return any(
            token in low
            for token in (
                "permission denied",
                "cannot get card index",
                "device or resource busy",
                "resource busy",
                "card index",
            )
        )

    @staticmethod
    def _is_missing_pcm_error(msg: str) -> bool:
        low = msg.lower()
        return any(
            token in low
            for token in (
                "unknown pcm",
                "unable to find definition",
                "cannot find pcm",
            )
        )

    def _start_stderr_drainer(self, stage: str, proc: subprocess.Popen) -> None:
        buf = bytearray()
        self._stderr_buffers[stage] = buf
        pipe = getattr(proc, "stderr", None)
        if pipe is None:
            return

        def _drain() -> None:
            try:
                while True:
                    chunk = pipe.read(512)
                    if not chunk:
                        break
                    if len(buf) < _MAX_CAPTURE_STDERR_BYTES:
                        buf.extend(chunk[: _MAX_CAPTURE_STDERR_BYTES - len(buf)])
            except Exception:
                pass

        thread = threading.Thread(
            target=_drain, name=f"recamera-vqe-stderr-{stage}", daemon=True
        )
        thread.start()
        self._stderr_threads.append(thread)

    def _collect_stage_errors(self) -> tuple[str, str]:
        for thread in list(self._stderr_threads):
            thread.join(timeout=0.3)
        arec = self._stderr_buffers.get("arecord", bytearray()).decode("utf-8", "replace").strip()
        ff = self._stderr_buffers.get("ffmpeg", bytearray()).decode("utf-8", "replace").strip()
        return arec, ff

    def _probe_first_chunk(self, n: int) -> Optional[bytes]:
        """Read the initial ``n`` bytes within ``self.open_timeout``."""
        proc = self._proc
        if not proc or not proc.stdout:
            return None
        fileno_fn = getattr(proc.stdout, "fileno", None)
        fd: Optional[int] = None
        if callable(fileno_fn):
            try:
                fd = fileno_fn()
            except (OSError, ValueError):
                fd = None
        if fd is None:
            return self._read_exact(n)

        deadline = time.monotonic() + self.open_timeout
        buf = bytearray()
        while len(buf) < n:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise TransportError(
                    f"timed out after {self.open_timeout:.2f}s waiting for initial "
                    f"audio from ALSA '{self._active_device}'",
                    operation="audio.vqe.open",
                    code="startup_timeout",
                    retryable=True,
                    details={"device": self._active_device, "timeout": self.open_timeout},
                )
            ready, _, _ = select.select([fd], [], [], remaining)
            if not ready:
                continue
            chunk = os.read(fd, n - len(buf))
            if not chunk:
                return None
            buf.extend(chunk)
        return bytes(buf)

    def _open_active_pipeline(self) -> None:
        if shutil.which(self.arecord_bin) is None:
            raise FileNotFoundError(f"{self.arecord_bin} not found on device")
        use_ffmpeg = self._needs_ffmpeg()
        if use_ffmpeg and shutil.which(self.ffmpeg_bin) is None:
            raise FileNotFoundError(f"{self.ffmpeg_bin} not found on device")

        read_bytes = self._read_chunk_bytes()
        self._stderr_buffers = {}
        self._stderr_threads = []
        try:
            self._arecord = subprocess.Popen(
                self._arecord_cmd(),
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                bufsize=read_bytes,
            )
            self._start_stderr_drainer("arecord", self._arecord)
            if use_ffmpeg:
                self._ffmpeg = subprocess.Popen(
                    self._ffmpeg_cmd(),
                    stdin=self._arecord.stdout,
                    stdout=subprocess.PIPE,
                    stderr=subprocess.PIPE,
                    bufsize=self._chunk_bytes,
                )
                self._start_stderr_drainer("ffmpeg", self._ffmpeg)
                if self._arecord.stdout:
                    self._arecord.stdout.close()
                self._proc = self._ffmpeg
            else:
                self._proc = self._arecord

            first = self._probe_first_chunk(read_bytes)
        except BaseException:
            self.close()
            raise

        if first is None:
            arec_err, ff_err = self._collect_stage_errors()
            self.close()
            combined = " ".join(
                p for p in (
                    f"[arecord] {arec_err}" if arec_err else "",
                    f"[ffmpeg] {ff_err}" if ff_err else "",
                ) if p
            )
            # Classify permission / busy BEFORE missing-PCM using stage-specific arecord stderr.
            if self._is_permission_or_busy_error(arec_err):
                raise AudioDeviceBusy(
                    f"arecord could not open ALSA '{self._active_device}': {combined}. "
                    "Verify /dev/snd permissions (root or 'audio' group) and that "
                    "no exclusive hw:0,0 holder is active.",
                    operation="audio.vqe.open",
                    details={"device": self._active_device},
                )
            if self._is_missing_pcm_error(arec_err):
                raise AudioDeviceNotFound(
                    f"ALSA VQE/AEC PCM '{self._active_device}' is not available on "
                    f"this firmware ({combined}). Firmware v1.3.x+ is required for "
                    f"VQE/AEC capture; pass fallback_raw=True only if falling back "
                    f"to raw non-AEC '{self.raw_fallback_device}' is acceptable.",
                    operation="audio.vqe.open",
                    code="vqe_pcm_unavailable",
                    details={
                        "device": self._active_device,
                        "fallback_raw": self.fallback_raw,
                    },
                )
            if "audio open error" in arec_err.lower():
                raise AudioDeviceBusy(
                    f"arecord could not open ALSA '{self._active_device}': {combined}. "
                    "Verify /dev/snd permissions (root or 'audio' group) and device availability.",
                    operation="audio.vqe.open",
                    details={"device": self._active_device},
                )
            raise RuntimeError(
                f"audio capture produced no audio from '{self._active_device}': "
                f"{combined or 'stream ended'}"
            )
        self._pending = first

    def open(self) -> "AiVqeAudioSource":
        self.close()
        self._active_device = self.device
        self._active_capture_ch = self.capture_ch
        self._active_mic_channel = self.mic_channel
        self._active_audio_filter = self.audio_filter
        try:
            self._open_active_pipeline()
            self._using_vqe = True
            return self
        except AudioDeviceNotFound as exc:
            if not self.fallback_raw:
                raise
            log.warning(
                "VQE/AEC ALSA PCM %r unavailable; falling back to raw non-AEC "
                "%r (capture_ch=%d, mic_channel=%d) because fallback_raw=True: %s",
                self.device,
                self.raw_fallback_device,
                self.raw_fallback_ch,
                self.raw_fallback_mic_channel,
                exc,
            )
            self._active_device = self.raw_fallback_device
            self._active_capture_ch = self.raw_fallback_ch
            self._active_mic_channel = self.raw_fallback_mic_channel
            self._active_audio_filter = self.raw_fallback_audio_filter
            self._open_active_pipeline()
            self._using_vqe = False
            return self

    def read(self) -> Optional[PcmFrame]:
        if self._pending is not None:
            raw, self._pending = self._pending, None
        else:
            raw = self._read_exact(self._read_chunk_bytes())
        if raw is None:
            self._using_vqe = False
            return None
        if not self._needs_ffmpeg() and self._active_capture_ch > 1:
            raw = _extract_s16le_channel(
                raw, self._active_capture_ch, self._active_mic_channel
            )
        return PcmFrame(
            pcm=raw, rate=self.target_rate, ch=self.target_ch, pts=time.monotonic()
        )

    def close(self) -> None:
        super().close()
        for thread in list(self._stderr_threads):
            try:
                if thread.is_alive():
                    thread.join(timeout=0.2)
            except RuntimeError:
                pass
        self._stderr_threads = []
        self._stderr_buffers = {}
        self._using_vqe = False


# --- Test / replay backend: WAV file as an AudioSource ----------------------- #
class WavFileAudioSource(AudioSource):
    """Replay a WAV file as a `PcmFrame` stream (16 kHz mono), for offline
    injection tests of the voice pipeline WITHOUT a live mic/RTSP.

    Reads the WAV, downmixes to mono + resamples to `target_rate` (reusing the
    same numpy helpers as the raw-hw capture path), then hands it out in fixed
    `chunk_ms` `PcmFrame`s exactly like a live source. Used by the on-device
    state-machine verification: feed a "<wake word> + <sentence>" WAV in and
    watch idle -> listening -> transcribing flow.

    `pad_silence_sec` appends trailing silence so the VAD reliably endpoints the
    final utterance even without an explicit flush(). `realtime=True` sleeps
    `chunk_ms` between reads to emulate a live capture cadence.
    """

    def __init__(
        self,
        path: str,
        *,
        target_rate: int = 16000,
        target_ch: int = 1,
        chunk_ms: int = 100,
        pad_silence_sec: float = 1.0,
        realtime: bool = False,
    ):
        self.path = path
        self.target_rate = int(target_rate)
        self.target_ch = int(target_ch)
        self.chunk_ms = int(chunk_ms)
        self.pad_silence_sec = float(pad_silence_sec)
        self.realtime = bool(realtime)
        self._samples = None            # int16 mono ndarray @ target_rate
        self._pos = 0
        self._chunk_samples = max(1, int(self.target_rate * self.chunk_ms / 1000))

    def open(self) -> "WavFileAudioSource":
        import numpy as np
        with wave.open(self.path) as wf:
            sr, n, ch = wf.getframerate(), wf.getnframes(), wf.getnchannels()
            raw = wf.readframes(n)
        arr = np.frombuffer(raw, dtype=np.int16)
        mono = _downmix_to_mono(arr, ch)
        out = _resample_linear(mono, sr, self.target_rate)
        if self.pad_silence_sec > 0:
            pad = np.zeros(int(self.target_rate * self.pad_silence_sec), dtype=np.int16)
            out = np.concatenate([out, pad])
        self._samples = np.ascontiguousarray(out, dtype=np.int16)
        self._pos = 0
        return self

    def read(self) -> Optional[PcmFrame]:
        # Snapshot the buffer: close() (owner teardown) may null it while this
        # reader sleeps below, and a torn read must end the stream rather than
        # raise into the caller's loop.
        samples = self._samples
        if samples is None or self._pos >= samples.size:
            return None
        if self.realtime:
            time.sleep(self.chunk_ms / 1000.0)
            samples = self._samples
            if samples is None or self._pos >= samples.size:
                return None
        chunk = samples[self._pos:self._pos + self._chunk_samples]
        self._pos += self._chunk_samples
        return PcmFrame(pcm=chunk.tobytes(), rate=self.target_rate,
                        ch=self.target_ch, pts=time.monotonic())

    def close(self) -> None:
        self._samples = None


# --- Factory ----------------------------------------------------------------- #
def open_audio_source(**kw) -> AudioSource:
    """Factory delegating to :func:`kit.adapters.registry.select_audio_source`.

    Defaults to ``prefer="ai_asr"`` (raw shared dsnoop PCM) for backward
    compatibility unless ``OfficialPcmSource`` is explicitly opted in.  On
    firmware v1.3.x+ pass ``prefer="ai_asr_vqe"`` (or ``"ai_vqe"``,
    ``"ai_kws_vqe"``, ``"ai_main_vqe"``) for AEC/VQE-cleaned capture, or pass
    ``fallback_raw=True`` to opt into raw ``ai_asr`` fallback when VQE PCMs are
    absent."""
    from .registry import select_audio_source
    return select_audio_source(**kw)
