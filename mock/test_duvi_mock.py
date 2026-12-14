"""Offline verification of the Duvi mock code. No real hardware or pip packages needed.

Run with portable/standard Python 3.10+:
    python test_duvi_mock.py

It stubs numpy, sounddevice, cv2 and bleak so the pure logic can be tested.
"""

import asyncio
import struct
import sys
import types
import zlib

import duvi_frames as f
from duvi_frames import (
    HELLO, HELLO_ACK, PHOTO_CHUNK, PHOTO_END, EVENT_TAP, decode, encode,
)


def check(condition, message):
    if not condition:
        raise AssertionError(message)
    print("PASS:", message)


# ---------------------------------------------------------------- duvi_frames
raw = encode(0x30, 42, b"hello")
parsed = decode(raw)
check(parsed["type"] == 0x30 and parsed["seq"] == 42, "frame roundtrip")
check(parsed["payload"] == b"hello", "payload preserved")
check(len(raw) == 8 + len(b"hello"), "frame length is 8-byte envelope + payload")

bad = bytearray(raw)
bad[-1] ^= 0xFF
try:
    decode(bytes(bad))
    raise AssertionError("bad CRC was accepted")
except ValueError as exc:
    check("CRC" in str(exc), "bad CRC rejected")

try:
    decode(b"\x01\x02\x03")
    raise AssertionError("short frame accepted")
except ValueError as exc:
    check("short" in str(exc), "short frame rejected")

wrong_ver = bytearray(raw)
wrong_ver[0] = 2
wrong_ver[-2:] = struct.pack("<H", f.crc16(bytes(wrong_ver[:-2])))
try:
    decode(bytes(wrong_ver))
    raise AssertionError("wrong version accepted")
except ValueError as exc:
    check("version" in str(exc), "unsupported version rejected")

for n in (0, 1, 511, 2000):
    frame = encode(0x12, n, b"x" * n)
    check(decode(frame)["payload"] == b"x" * n, f"payload size {n} survives")


# ---------------------------------------------------------------- mock device
np_stub = types.ModuleType("numpy")
np_stub.int16 = "int16"
np_stub.frombuffer = lambda *a, **k: types.SimpleNamespace(
    reshape=lambda *x: [[0]]
)
sys.modules["numpy"] = np_stub

sd_stub = types.ModuleType("sounddevice")

class _Stream:
    def __init__(self, **kwargs):
        self.kwargs = kwargs

    def start(self):
        pass

    def stop(self):
        pass

    def close(self):
        pass

sd_stub.InputStream = _Stream
sd_stub.OutputStream = _Stream
sys.modules["sounddevice"] = sd_stub

cv2_stub = types.ModuleType("cv2")
cv2_stub.IMWRITE_JPEG_QUALITY = 1
_FAKE_JPEG = bytes(range(256)) * 200  # 51,200 bytes, realistic VGA size

class _Jpeg:
    def tobytes(self):
        return _FAKE_JPEG

class _Cam:
    def __init__(self, *args, **kwargs):
        pass

    def read(self):
        return True, object()

    def release(self):
        pass

cv2_stub.VideoCapture = _Cam
cv2_stub.resize = lambda frame, size: frame
cv2_stub.imencode = lambda ext, frame, params: (True, _Jpeg())
sys.modules["cv2"] = cv2_stub

import mock_eyewear as m  # noqa: E402

dev = m.MockEyewearDevice()
check(dev.connect()["capabilities"] == 0b111, "mock advertises mic+speaker+camera")

hello = decode(dev.hello())
check(hello["type"] == HELLO, "HELLO frame emitted")

events = []
dev.onEvent(events.append)
check(dev.inject("tap double"), "event injection recognized")
check(events and events[0]["type"] == EVENT_TAP, "EVENT_TAP emitted")
check(events[0]["payload"] == b"double", "tap payload correct")

frames, blob = dev.capturePhoto(1)
check(len(frames) > 2, "photo produced multiple chunks")
check(all(len(fr) <= 511 for fr in frames), "all frames fit BLE MTU")
check(frames[0][1] == PHOTO_CHUNK, "photo starts with PHOTO_CHUNK")
check(frames[-1][1] == PHOTO_END, "photo ends with PHOTO_END")

chunks = {}
end = None
for fr in frames:
    p = decode(fr)
    if p["type"] == PHOTO_CHUNK:
        pid, idx, count = struct.unpack("<IHH", p["payload"][:8])
        chunks[idx] = p["payload"][8:]
    else:
        end = p["payload"]
reassembled = b"".join(chunks[i] for i in sorted(chunks))
check(reassembled == blob, "JPEG reassembles exactly")
total, crc = struct.unpack("<II", end)
check(total == len(blob) and crc == zlib.crc32(blob), "PHOTO_END CRC-32 matches")

sent = []
dev.onEvent(sent.append)
dev.playAudio(b"\x01" * 2000)
queued = []
while not dev.audio_q.empty():
    queued.append(dev.audio_q.get_nowait())
check([len(c) for c in queued] == [640, 640, 640, 80], "audio chunked into 640-byte frames")
dev.playClear()
check(dev.audio_q.empty(), "PLAY_CLEAR drains playback queue")


# ---------------------------------------------------------------- halo smoke
bleak_stub = types.ModuleType("bleak")

class _Device:
    address = "AA:BB:CC:DD:EE:FF"
    name = "Halo XX"

class _Client:
    def __init__(self, address):
        self.address = address
        self.is_connected = True
        self.notify_cb = None

    async def __aenter__(self):
        return self

    async def __aexit__(self, *args):
        return False

    async def read_gatt_char(self, uuid):
        return bytearray([72])

    async def start_notify(self, uuid, callback):
        self.notify_cb = callback

    async def write_gatt_char(self, uuid, data, response=False):
        wire = bytes(data)
        assert wire[0] == 0x01, "host must prepend the Lua 0x01 data marker"
        assert decode(wire[1:])["type"] == HELLO, "host wrote a HELLO frame"
        if self.notify_cb:
            self.notify_cb(None, b"\x01" + encode(HELLO_ACK, 1, b"ok"))

    async def stop_notify(self, uuid):
        self.notify_cb = None

class _Scanner:
    @staticmethod
    async def discover(service_uuids=None, timeout=None):
        return [_Device()]

bleak_stub.BleakScanner = _Scanner
bleak_stub.BleakClient = _Client
sys.modules["bleak"] = bleak_stub

import halo_smoke  # noqa: E402

asyncio.run(halo_smoke.main())
check(True, "halo_smoke.py handshake path completes")
print("\nALL TESTS PASSED")
