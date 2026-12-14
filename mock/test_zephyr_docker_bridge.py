"""End-to-end Windows host -> Docker QEMU Cortex-M55 Zephyr OS bridge test.

Connects over TCP (127.0.0.1:7230) to QEMU's UART1 inside the running
halo-firmware-ci Docker container, where applications/duvi (Zephyr 3.6.0 on
ARM Cortex-M55) processes real 0x01-marked GATT writes and emits GATT TX
notifications back to Windows Python (including unmodified halo_smoke.py).
"""

import asyncio
import os
import struct
import sys
import types

import duvi_frames as f

HOST = os.environ.get("DUVI_QEMU_HOST", "127.0.0.1")
PORT = int(os.environ.get("DUVI_QEMU_PORT", "7230"))

LUA_SERVICE = "7A230001-5475-A6A4-654C-8431F6AD49C4"
RX = "7A230002-5475-A6A4-654C-8431F6AD49C4"
TX = "7A230003-5475-A6A4-654C-8431F6AD49C4"
BATTERY_LEVEL = "00002a19-0000-1000-8000-00805f9b34fb"


class QemuZephyrDevice:
    def __init__(self):
        self.address = f"{HOST}:{PORT}"
        self.name = "Halo Zephyr-QEMU"


class QemuBleakScanner:
    @staticmethod
    async def discover(service_uuids=None, timeout=None):
        return [QemuZephyrDevice()]


class QemuBleakClient:
    def __init__(self, address=None):
        self.address = address or f"{HOST}:{PORT}"
        self.is_connected = False
        self._reader = None
        self._writer = None
        self._notify_cb = None
        self._rx_task = None

    async def __aenter__(self):
        self._reader, self._writer = await asyncio.open_connection(HOST, PORT)
        self.is_connected = True
        self._rx_task = asyncio.create_task(self._read_loop())
        return self

    async def __aexit__(self, *args):
        self.is_connected = False
        if self._rx_task is not None:
            self._rx_task.cancel()
            try:
                await self._rx_task
            except (asyncio.CancelledError, Exception):
                pass
        if self._writer is not None:
            self._writer.close()
            try:
                await self._writer.wait_closed()
            except Exception:
                pass
        return False

    async def _read_loop(self):
        try:
            while self.is_connected:
                hdr = await self._reader.readexactly(2)
                (pkt_len,) = struct.unpack("<H", hdr)
                wire = await self._reader.readexactly(pkt_len)
                if self._notify_cb is not None:
                    self._notify_cb(TX, bytearray(wire))
        except (asyncio.IncompleteReadError, asyncio.CancelledError):
            return

    async def _send_packet(self, payload: bytes):
        pkt = struct.pack("<H", len(payload)) + payload
        self._writer.write(pkt)
        await self._writer.drain()

    async def read_gatt_char(self, uuid):
        if uuid == BATTERY_LEVEL:
            return bytearray([85])
        raise KeyError(uuid)

    async def start_notify(self, uuid, callback):
        if uuid != TX:
            raise KeyError(uuid)
        self._notify_cb = callback

    async def stop_notify(self, uuid):
        self._notify_cb = None

    async def write_gatt_char(self, uuid, data, response=False):
        if uuid != RX:
            raise KeyError(uuid)
        wire = bytes(data)
        if not wire or wire[0] != 0x01:
            raise ValueError("missing Halo 0x01 data marker")
        await self._send_packet(wire)

    async def inject_button(self, kind: str):
        await self._send_packet(b"\xF1" + kind.encode("utf-8"))

    async def inject_tap(self, kind: str):
        await self._send_packet(b"\xF2" + kind.encode("utf-8"))


async def wait_for_frame(inbox: asyncio.Queue, timeout: float = 3.0) -> dict:
    wire = await asyncio.wait_for(inbox.get(), timeout=timeout)
    assert wire[:1] == b"\x01", f"missing 0x01 marker on TX: {wire!r}"
    return f.decode(wire[1:])


async def direct_bridge_test():
    inbox = asyncio.Queue()

    async with QemuBleakClient() as client:
        await client.start_notify(TX, lambda _s, data: inbox.put_nowait(bytes(data)))

        # 1. HELLO -> HELLO_ACK + BATTERY (from Zephyr adc_emul)
        hello_payload = b"\x01\x07DUVI0001\x00\x00\x00\x00"
        await client.write_gatt_char(RX, b"\x01" + f.encode(f.HELLO, 10, hello_payload), response=True)
        reply = await wait_for_frame(inbox)
        assert reply["type"] == f.HELLO_ACK and reply["seq"] == 10, f"bad HELLO_ACK: {reply}"
        print("PASS: Windows -> Docker QEMU Zephyr HELLO -> HELLO_ACK")

        bat = await wait_for_frame(inbox)
        assert bat["type"] == f.BATTERY and len(bat["payload"]) == 1, f"bad BATTERY: {bat}"
        print(f"PASS: Docker Zephyr adc_emul emitted BATTERY ({bat['payload'][0]}%)")

        # 2. START_MIC -> ACK
        await client.write_gatt_char(RX, b"\x01" + f.encode(f.START_MIC, 11, b""), response=True)
        reply = await wait_for_frame(inbox)
        assert reply["type"] == f.ACK and reply["seq"] == 11, f"bad START_MIC ACK: {reply}"
        print("PASS: Windows -> Docker QEMU Zephyr START_MIC -> ACK")

        # 3. PING -> PONG payload roundtrip
        await client.write_gatt_char(RX, b"\x01" + f.encode(f.PING, 12, b"win->zephyr"), response=True)
        reply = await wait_for_frame(inbox)
        assert reply["type"] == f.PONG and reply["seq"] == 12 and reply["payload"] == b"win->zephyr"
        print("PASS: Windows -> Docker QEMU Zephyr PING -> PONG ('win->zephyr')")

        # 4. Bad CRC -> ERROR (0x02)
        bad = bytearray(f.encode(f.STOP_MIC, 13, b""))
        bad[-1] ^= 0xFF
        await client.write_gatt_char(RX, b"\x01" + bytes(bad), response=True)
        reply = await wait_for_frame(inbox)
        assert reply["type"] == f.ERROR and reply["seq"] == 13 and reply["payload"][0] == 0x02
        print("PASS: Windows -> Docker QEMU Zephyr bad CRC -> ERROR (0x02)")

        # 5. Simulated hardware button & IMU tap -> TX notifications back to Windows
        await client.inject_button("single")
        reply = await wait_for_frame(inbox)
        assert reply["type"] == f.EVENT_BUTTON and reply["payload"] == b"single"
        print("PASS: Zephyr OS button interrupt -> Windows EVENT_BUTTON ('single')")

        await client.inject_tap("double")
        reply = await wait_for_frame(inbox)
        assert reply["type"] == f.EVENT_TAP and reply["payload"] == b"double"
        print("PASS: Zephyr OS IMU tap -> Windows EVENT_TAP ('double')")


async def main():
    await direct_bridge_test()

    bleak_stub = types.ModuleType("bleak")
    bleak_stub.BleakScanner = QemuBleakScanner
    bleak_stub.BleakClient = QemuBleakClient
    sys.modules["bleak"] = bleak_stub

    import halo_smoke  # noqa: E402

    await halo_smoke.main()
    print("PASS: unmodified halo_smoke.py completed handshake with live Docker Zephyr OS")
    print("\nALL WINDOWS <-> DOCKER ZEPHYR OS BRIDGE TESTS PASSED")


if __name__ == "__main__":
    asyncio.run(main())
