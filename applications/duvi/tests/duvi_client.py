"""Shared Duvi Eyewear Protocol v1 client for BLE (real Halo) and TCP (QEMU)."""

import asyncio
import struct
import sys
from pathlib import Path
from typing import Optional

THIS_DIR = Path(__file__).resolve().parent
MOCK_DIR = THIS_DIR.parents[3] / "mock"
if MOCK_DIR.exists() and str(MOCK_DIR) not in sys.path:
    sys.path.insert(0, str(MOCK_DIR))

import duvi_frames as f  # noqa: E402

LUA_SERVICE_UUID = "7A230001-5475-A6A4-654C-8431F6AD49C4"
RX_CHAR_UUID = "7A230002-5475-A6A4-654C-8431F6AD49C4"
TX_CHAR_UUID = "7A230003-5475-A6A4-654C-8431F6AD49C4"
DATA_MARKER = 0x01


def add_common_args(parser) -> None:
    parser.add_argument(
        "--name",
        default=None,
        help='BLE device name, e.g. "Halo AB" (omit to pick nearest Halo)',
    )
    parser.add_argument(
        "--qemu",
        action="store_true",
        help="Connect to QEMU TCP bridge (127.0.0.1:7230) instead of BLE",
    )
    parser.add_argument("--host", default="127.0.0.1", help="QEMU bridge host")
    parser.add_argument("--port", type=int, default=7230, help="QEMU bridge port")


class DuviClient:
    def __init__(self, transport: str, name: Optional[str] = None, host: str = "127.0.0.1", port: int = 7230):
        self.transport = transport
        self.name = name
        self.host = host
        self.port = port
        self._seq = 1
        self._inbox: asyncio.Queue = asyncio.Queue()
        self._ble = None
        self._reader: Optional[asyncio.StreamReader] = None
        self._writer: Optional[asyncio.StreamWriter] = None
        self._rx_task: Optional[asyncio.Task] = None
        self.device_label = ""

    async def connect(self) -> None:
        if self.transport == "qemu":
            self._reader, self._writer = await asyncio.open_connection(self.host, self.port)
            self._rx_task = asyncio.create_task(self._tcp_rx_loop())
            self.device_label = f"QEMU({self.host}:{self.port})"
            return

        try:
            from bleak import BleakClient, BleakScanner
        except ImportError as exc:
            raise RuntimeError(
                "bleak is required for BLE tests. Run with `uv run` or install bleak."
            ) from exc

        devices = await BleakScanner.discover(timeout=6.0, return_adv=True)
        matches = []
        for dev, adv in devices.values():
            uuids = [u.lower() for u in (adv.service_uuids or [])]
            dev_name = dev.name or adv.local_name or ""
            if self.name:
                if dev_name == self.name:
                    matches.append((adv.rssi or -100, dev, dev_name))
            elif LUA_SERVICE_UUID.lower() in uuids or dev_name.startswith("Halo") or dev_name.startswith("Duvi"):
                matches.append((adv.rssi or -100, dev, dev_name))

        if not matches:
            target = f"named {self.name!r}" if self.name else "advertising Duvi/Halo BLE service"
            raise RuntimeError(f"No BLE eyewear found ({target})")

        matches.sort(key=lambda item: item[0], reverse=True)
        _, dev, dev_name = matches[0]
        self.device_label = f"{dev_name or dev.address} ({dev.address})"

        client = BleakClient(dev)
        await client.connect()
        self._ble = client

        def _on_notify(_sender, data: bytearray):
            if data and data[0] == DATA_MARKER:
                try:
                    self._inbox.put_nowait(f.decode(bytes(data[1:])))
                except Exception as exc:
                    self._inbox.put_nowait({"_decode_error": str(exc), "raw": bytes(data)})

        await client.start_notify(TX_CHAR_UUID, _on_notify)

    async def _tcp_rx_loop(self) -> None:
        assert self._reader is not None
        try:
            while True:
                hdr = await self._reader.readexactly(2)
                (pkt_len,) = struct.unpack("<H", hdr)
                wire = await self._reader.readexactly(pkt_len)
                if wire and wire[0] == DATA_MARKER:
                    try:
                        await self._inbox.put(f.decode(wire[1:]))
                    except Exception as exc:
                        await self._inbox.put({"_decode_error": str(exc), "raw": wire})
        except (asyncio.IncompleteReadError, asyncio.CancelledError):
            return

    async def send(self, kind: int, payload: bytes = b"") -> int:
        seq = self._seq
        self._seq = (self._seq + 1) & 0xFFFF
        frame = bytes([DATA_MARKER]) + f.encode(kind, seq, payload)
        if self.transport == "qemu":
            assert self._writer is not None
            self._writer.write(struct.pack("<H", len(frame)) + frame)
            await self._writer.drain()
        else:
            assert self._ble is not None
            await self._ble.write_gatt_char(RX_CHAR_UUID, frame, response=False)
        return seq

    async def recv(self, timeout: float = 3.0) -> dict:
        msg = await asyncio.wait_for(self._inbox.get(), timeout=timeout)
        if "_decode_error" in msg:
            raise RuntimeError(f"Frame decode error: {msg['_decode_error']}")
        return msg

    async def recv_type(self, expected_type: int, timeout: float = 5.0) -> dict:
        deadline = asyncio.get_event_loop().time() + timeout
        while True:
            rem = deadline - asyncio.get_event_loop().time()
            if rem <= 0:
                raise asyncio.TimeoutError(f"Timed out waiting for type 0x{expected_type:02x}")
            msg = await self.recv(timeout=rem)
            if msg["type"] == expected_type:
                return msg

    async def hello(self) -> dict:
        device_id = b"DUVI-TEST".ljust(12, b"\x00")[:12]
        await self.send(f.HELLO, bytes([f.VERSION, 0x07]) + device_id)
        return await self.recv_type(f.HELLO_ACK, timeout=4.0)

    async def close(self) -> None:
        if self._rx_task:
            self._rx_task.cancel()
            try:
                await self._rx_task
            except asyncio.CancelledError:
                pass
        if self._writer:
            self._writer.close()
        if self._ble and self._ble.is_connected:
            await self._ble.disconnect()


async def connect_from_args(args) -> DuviClient:
    transport = "qemu" if args.qemu else "ble"
    client = DuviClient(transport, name=args.name, host=args.host, port=args.port)
    await client.connect()
    return client
