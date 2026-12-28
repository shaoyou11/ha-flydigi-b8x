"""B8X codec derived from the official Android SDK and verified captures."""
import re
from dataclasses import dataclass

SERVICE = '0000ffe0-0000-1000-8000-00805f9b34fb'
WRITE = '0000ffe1-0000-1000-8000-00805f9b34fb'
NOTIFY = '0000ffe4-0000-1000-8000-00805f9b34fb'
STATUS_QUERY = b'\x13'
FIRMWARE_QUERY = b'\x52\x00'
CAPTURE_FIRMWARE = '0.5.5'
NORMAL_MAX = 4500
MANUAL_MAX = 5500
EFFECTS = {
    '流光': 0x03, '切换': 0x04, '呼吸': 0x05, '渐变': 0x06,
    '常亮': 0x0B, '变频旋转': 0x0C, '多色旋转': 0x10, '跳动': 0x11,
}


@dataclass(frozen=True)
class Status:
    cold_temperature: float
    hot_temperature: int
    rpm: int
    light: bool
    wind_level: int
    cold_level: int
    mode_raw: int
    raw: str
    target: int
    effect: int
    overclock: bool
    cold_protection: bool
    firmware_version: str | None = None

    @property
    def effect_name(self):
        return next((name for name, code in EFFECTS.items() if code == self.effect), None)

    @property
    def can_select_effect(self):
        return (self.firmware_version == CAPTURE_FIRMWARE and self.mode_raw in (0, 1) and self.light
                and not self.overclock and self.effect_name is not None)

    def wind_max(self, allow_high_wind):
        if (allow_high_wind and self.mode_raw == 1 and not self.overclock
                and self.firmware_version == CAPTURE_FIRMWARE):
            return MANUAL_MAX
        return NORMAL_MAX


def parse_status(data):
    frame = bytes(data)
    if len(frame) != 20 or frame[0] != 0x13:
        raise ValueError('Not a complete B8X status frame')
    if frame[8] > 9 or frame[14] not in (0, 255):
        raise ValueError('Invalid B8X status fields')
    integer = int.from_bytes(frame[7:8], signed=True)
    fraction = frame[8] / 10
    return Status(
        cold_temperature=round(integer - fraction if integer < 0 else integer + fraction, 1),
        hot_temperature=int.from_bytes(frame[9:10], signed=True),
        rpm=frame[12] * 100 + frame[13], light=frame[14] == 255,
        wind_level=frame[4] * 100 + frame[5], cold_level=frame[3],
        mode_raw=frame[2] >> 4, raw=frame.hex(), target=frame[6], effect=frame[15],
        overclock=bool(frame[17] & 0x80), cold_protection=bool(frame[17] & 0x01),
    )


def parse_firmware(data):
    """A bare NUL-terminated dotted ASCII version, optionally padded with zeros."""
    version, terminator, padding = bytes(data).partition(b'\0')
    if (not terminator or len(data) > 20 or len(version) > 16 or any(padding)
            or not re.fullmatch(rb'[0-9]+(?:\.[0-9]+)+', version)):
        raise ValueError('Invalid B8X firmware response')
    return version.decode('ascii')


def light_command(enabled):
    if type(enabled) is not bool:
        raise ValueError('Light state must be boolean')
    return bytes((0x10, 255 if enabled else 0))


def effect_command(status, effect):
    """Select only a known effect. Do not replay colors or multi-part settings."""
    if type(effect) is not int or effect not in EFFECTS.values():
        raise ValueError('Unknown B8X effect')
    if not status.can_select_effect:
        raise ValueError('Effect selection requires a known active effect on B8X 0.5.5 without overclock')
    packet = bytes((0x50, effect)) + bytes(17)
    return packet + bytes((sum(packet) & 0xff,))


def level_command(status, kind, value, *, allow_high_wind=False):
    if type(value) is not int:
        raise ValueError('Level must be an integer')
    if status.mode_raw not in (0, 1) or status.overclock:
        raise ValueError('Only non-overclock automatic and manual modes are supported')
    wind, cold, mode = status.wind_level, status.cold_level, status.mode_raw
    if kind == 'wind':
        wind = value
    elif kind == 'cold':
        cold = value
    elif kind == 'mode' and value in (0, 1):
        mode = value
    else:
        raise ValueError('Invalid B8X command or mode')

    # A grouped write also replays the other settings. Never carry a high
    # setting across modes or re-encode a malformed low byte as a valid level.
    maximum = NORMAL_MAX if kind == 'mode' else status.wind_max(allow_high_wind)
    if kind != 'wind' and bytes.fromhex(status.raw)[5] != 0:
        raise ValueError('Invalid B8X wind step in device response')
    if not 92 <= cold <= 175 or not 4000 <= wind <= maximum or wind % 100:
        raise ValueError(f'B8X requires cold 92–175 and wind 4000–{maximum} in steps of 100')
    return bytes((0x20, mode, cold, *divmod(wind, 100), status.target, 92, 40, 0))
