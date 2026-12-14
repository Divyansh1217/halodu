"""Duvi Eyewear Protocol v1 frame codec.

Shared by the mock device and the real Halo BLE adapter. Frame layout:

    version(1) type(1) seq(2 LE) length(2 LE) payload(N) crc16(2 LE)

The firmware's Lua RX/TX channel adds its own 0x01 marker byte; this module
works on the bytes *after* that marker.
"""

import struct

VERSION = 0x01

# Message types from duvi_eyewear_protocol_v1.md section 4.1
HELLO = 0x01
HELLO_ACK = 0x02
ACK = 0x03
ERROR = 0x04
START_MIC = 0x10
STOP_MIC = 0x11
MIC_DATA = 0x12
PLAY_START = 0x20
AUDIO_DATA = 0x21
PLAY_STOP = 0x22
PLAY_CLEAR = 0x23
CAPTURE = 0x30
PHOTO_CHUNK = 0x31
PHOTO_END = 0x32
EVENT_BUTTON = 0x40
EVENT_TAP = 0x41
BATTERY = 0x42
PING = 0x50
PONG = 0x51
STATE = 0x60


def crc16(data: bytes) -> int:
    """CRC-16/CCITT-FALSE, initial 0xFFFF, poly 0x1021, no reflection."""
    crc = 0xFFFF
    for b in data:
        crc ^= b << 8
        for _ in range(8):
            if crc & 0x8000:
                crc = ((crc << 1) ^ 0x1021) & 0xFFFF
            else:
                crc = (crc << 1) & 0xFFFF
    return crc


def encode(kind: int, seq: int, payload: bytes = b"") -> bytes:
    """Build a Duvi frame. Caller keeps writes <= firmware max_length()."""
    payload = bytes(payload)
    if len(payload) > 0xFFFF:
        raise ValueError("payload too large")
    body = struct.pack("<BBHH", VERSION, kind & 0xFF, seq & 0xFFFF, len(payload)) + payload
    return body + struct.pack("<H", crc16(body))


def decode(raw: bytes) -> dict:
    """Parse and verify a Duvi frame. Raises ValueError on malformed input."""
    raw = bytes(raw)
    if len(raw) < 8:
        raise ValueError("short frame")
    ver, kind, seq, length = struct.unpack("<BBHH", raw[:6])
    if ver != VERSION:
        raise ValueError("unsupported version")
    if len(raw) != 8 + length:
        raise ValueError("length mismatch")
    body = raw[:-2]
    expected = struct.unpack("<H", raw[-2:])[0]
    if crc16(body) != expected:
        raise ValueError("bad CRC")
    return {"type": kind, "seq": seq, "payload": raw[6:6 + length]}
