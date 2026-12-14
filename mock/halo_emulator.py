"""Fake Halo BLE peripheral for testing the real Duvi host BLE path.

Runs the actual main.lua through Lupa and exposes the Halo Lua GATT service
with the same 0x01 data-marker framing as real firmware. No radio is used:
it is an in-process stand-in for the glasses, not a Bluetooth peripheral.
"""

import os

from lupa import LuaRuntime

from duvi_frames import HELLO, HELLO_ACK, START_MIC, ACK, EVENT_TAP, decode

MOCK_DIR = os.path.dirname(os.path.abspath(__file__))

LUA_SERVICE = "7A230001-5475-A6A4-654C-8431F6AD49C4"
RX = "7A230002-5475-A6A4-654C-8431F6AD49C4"
TX = "7A230003-5475-A6A4-654C-8431F6AD49C4"
BATTERY_LEVEL = "00002a19-0000-1000-8000-00805f9b34fb"


class FakeDevice:
    def __init__(self):
        self.address = "11:22:33:44:55:66"
        self.name = "Halo DU"


class FakeBleakClient:
    def __init__(self, address=None):
        self.address = address or FakeDevice().address
        self.is_connected = True
        self.notify_cb = None
        self.sent = []
        self._buttons = {}
        self._tap = {}
        self._receive_cb = None

        previous = os.getcwd()
        os.chdir(MOCK_DIR)
        try:
            self.lua = LuaRuntime(encoding=None)
            with open(os.path.join(MOCK_DIR, "lua_frame_stub.lua"), "r", encoding="utf-8") as handle:
                self.lua.execute(handle.read())

            frame = self.lua.globals().frame
            frame.bluetooth.send = self._lua_send
            frame.button.single = lambda cb: self._buttons.__setitem__("single", cb)
            frame.button.double = lambda cb: self._buttons.__setitem__("double", cb)
            frame.imu.tap_callback = lambda cb: self._tap.__setitem__("cb", cb)

            self.lua.globals().run_main()
            self._receive_cb = frame.received
        finally:
            os.chdir(previous)

        self.frame = frame

    def _lua_send(self, data):
        raw = bytes(data)
        self.sent.append(raw)
        if self.notify_cb is not None:
            self.notify_cb(None, b"\x01" + raw)

    async def __aenter__(self):
        return self

    async def __aexit__(self, *args):
        self.is_connected = False
        return False

    async def read_gatt_char(self, uuid):
        if uuid == BATTERY_LEVEL:
            return bytearray([72])
        raise KeyError(uuid)

    async def start_notify(self, uuid, callback):
        self.notify_cb = callback

    async def stop_notify(self, uuid):
        self.notify_cb = None

    async def write_gatt_char(self, uuid, data, response=False):
        if uuid != RX:
            raise KeyError(uuid)
        wire = bytes(data)
        if not wire or wire[0] != 0x01:
            raise ValueError("missing Lua 0x01 data marker")
        self._receive_cb(wire[1:])

    def inject_tap(self, kind):
        cb = self._tap.get("cb")
        if cb is None:
            raise RuntimeError("no tap callback registered")
        cb(kind.encode("utf-8"))

    def inject_button(self, kind):
        cb = self._buttons.get(kind)
        if cb is None:
            raise RuntimeError("no button callback registered")
        cb()


class FakeBleakScanner:
    def __init__(self, *args, **kwargs):
        pass

    @staticmethod
    async def discover(service_uuids=None, timeout=None):
        return [FakeDevice()]
