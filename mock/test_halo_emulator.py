"""Verify that the Duvi host BLE code works against the in-process fake Halo.

This stubs only the bleak module. Everything else is real: main.lua runs in
Lupa, duvi_frames is the shared codec, and halo_smoke.py is the host code.
"""

import asyncio
import sys
import types

import duvi_frames as f
from halo_emulator import FakeBleakClient, FakeBleakScanner, RX, TX

bleak_stub = types.ModuleType("bleak")
bleak_stub.BleakScanner = FakeBleakScanner
bleak_stub.BleakClient = FakeBleakClient
sys.modules["bleak"] = bleak_stub


async def direct_test():
    received = []
    client = FakeBleakClient("11:22:33:44:55:66")
    async with client:
        await client.start_notify(TX, lambda _s, data: received.append(bytes(data)))

        await client.write_gatt_char(
            RX,
            b"\x01" + f.encode(f.HELLO, 1, b"\x01\x07DUVI0001\x00\x00\x00\x00"),
            response=True,
        )
        decoded = [f.decode(wire[1:]) for wire in received if wire[:1] == b"\x01"]
        assert any(frame["type"] == f.HELLO_ACK for frame in decoded), "no HELLO_ACK from fake Halo"
        print("PASS: real host HELLO -> fake Halo HELLO_ACK")

        client.inject_tap("double")
        received.clear()
        await client.write_gatt_char(RX, b"\x01" + f.encode(f.START_MIC, 2, b""), response=True)
        decoded = [f.decode(wire[1:]) for wire in received if wire[:1] == b"\x01"]
        assert any(frame["type"] == f.ACK and frame["seq"] == 2 for frame in decoded), "no START_MIC ACK"
        print("PASS: real host START_MIC -> fake Halo ACK")

        client.inject_button("single")
        frames = [f.decode(raw) for raw in client.sent]
        assert any(frame["type"] == f.EVENT_TAP for frame in frames), "no EVENT_TAP from Lua"
        assert any(frame["type"] == 0x40 for frame in frames), "no EVENT_BUTTON from Lua"
        assert all(len(raw) <= 511 for raw in client.sent), "frame exceeded MTU"
        print("PASS: fake Halo emits Lua tap and button events within MTU")


asyncio.run(direct_test())

import halo_smoke  # noqa: E402

asyncio.run(halo_smoke.main())
print("PASS: halo_smoke.py works unchanged against fake Halo")
print("\nALL EMULATOR TESTS PASSED")
