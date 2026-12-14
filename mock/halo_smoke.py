"""Go/no-go smoke test for Duvi host -> real Brilliant Labs Halo.

Proves the host can scan, connect, read battery, subscribe to TX and complete
a HELLO / HELLO_ACK handshake over the Lua GATT service.

Requirements: pip install bleak
Usage: python halo_smoke.py
"""

import asyncio
import struct

from bleak import BleakClient, BleakScanner

from duvi_frames import HELLO, HELLO_ACK, decode, encode

LUA_SERVICE = "7A230001-5475-A6A4-654C-8431F6AD49C4"
RX = "7A230002-5475-A6A4-654C-8431F6AD49C4"
TX = "7A230003-5475-A6A4-654C-8431F6AD49C4"
BATTERY_LEVEL = "00002a19-0000-1000-8000-00805f9b34fb"

DEVICES_TO_SHOW = 10
WAIT_FOR_ACK = 2.0


async def main():
    devices = await BleakScanner.discover(service_uuids=[LUA_SERVICE], timeout=10.0)
    if not devices:
        raise SystemExit("No Halo advertising the Duvi/Lua service")

    for d in devices[:DEVICES_TO_SHOW]:
        print("found", d.address, d.name)

    target = devices[0]
    async with BleakClient(target.address) as client:
        print("connected:", client.is_connected)
        try:
            level = await client.read_gatt_char(BATTERY_LEVEL)
            print("battery:", list(level))
        except Exception as exc:                  # noqa: BLE001 - diagnostic only
            print("battery read failed:", exc)

        received = []

        def on_notify(_sender, data):
            wire = bytes(data)
            if not wire or wire[0] != 0x01:
                print("ignored frame without 0x01 marker")
                return
            try:
                received.append(decode(wire[1:]))
            except ValueError as exc:
                print("ignored malformed frame:", exc)

        await client.start_notify(TX, on_notify)

        capabilities = 0b00000111  # mic + speaker + camera
        payload = struct.pack("<BB8sI", 1, capabilities, b"DUVI0001", 0)
        # The Lua channel uses 0x01 as its data marker. duvi_frames.encode()
        # builds the bytes AFTER that marker.
        await client.write_gatt_char(RX, b"\x01" + encode(HELLO, 1, payload), response=True)

        await asyncio.sleep(WAIT_FOR_ACK)
        print("frames received:", [(f["type"], f["seq"]) for f in received])

        if not any(f["type"] == HELLO_ACK for f in received):
            raise SystemExit("FAIL: no HELLO_ACK from Halo")

        print("PASS: Duvi host can see and talk to Halo")
        await client.stop_notify(TX)


if __name__ == "__main__":
    asyncio.run(main())
