"""Identify Seeed Studio 16 Mic Array firmware by USB ID and capture mode."""

import re
from pathlib import Path

# Vendor/product, UAC product string and fixed sample rate from xua_conf.h.
IMAGES = {
    "2886:0201": ("16 Mic Array(96K)", 96000),
    "2886:0202": ("16 Mic Array(48K)", 48000),
}


def audio_rates(usb_id, header):
    """Use the product name only when ALSA has no USB ID."""
    if usb_id:
        return (IMAGES[usb_id][1],) if usb_id in IMAGES else ()
    name = header.partition(" at ")[0].strip()
    for product, rate in IMAGES.values():
        if name in (product, "Seeed Studio " + product):
            return (rate,)
    return ()


def supports_capture(stream, fs):
    """All required fields must belong to the same capture alternate setting."""
    capture = stream.partition("Capture:")[2].partition("Playback:")[0]
    for alt in re.split(r"(?m)^\s*Altset\s+\d+\s*$", capture):
        fields = dict(
            line.strip().split(": ", 1)
            for line in alt.splitlines()
            if ": " in line.strip()
        )
        if (
            fields.get("Channels") == "16"
            and fields.get("Format") == "S32_LE"
            and str(fs) in re.findall(r"\d+", fields.get("Rates", ""))
        ):
            return True
    return False


class ArrayError(RuntimeError):
    """A stable reason code for each viewer, with the original diagnostic for logs."""

    def __init__(self, code, message):
        super().__init__(message)
        self.code = code


def alsa_device(root=Path("/proc/asound"), fs=96000):
    matches = []
    recognized = False
    for path in root.glob("card[0-9]*/stream0"):
        try:
            stream = path.read_text()
            uid = path.parent / "usbid"
            usb_id = uid.read_text().strip().lower() if uid.exists() else ""
        except OSError:
            # The card may be removed during enumeration.
            continue
        rates = audio_rates(usb_id, stream.partition("\n")[0])
        if not rates:
            continue
        recognized = True
        if fs in rates and supports_capture(stream, fs):
            matches.append("hw:" + path.parent.name[4:] + ",0")
    if len(matches) > 1:
        raise ArrayError("arrayMultiple", "检测到多块匹配的 16 Mic Array，请仅连接一块")
    if not matches:
        if recognized:
            raise ArrayError(
                "arrayFormat",
                f"阵列需支持 {fs // 1000} kHz、16 通道、S32_LE，请检查固件和 USB 速率",
            )
        raise ArrayError("arrayMissing", "未找到 16 Mic Array，请检查 USB 连接")
    return matches[0]
