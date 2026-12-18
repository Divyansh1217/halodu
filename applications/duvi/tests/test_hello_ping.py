# /// script
# requires-python = ">=3.10,<3.14"
# dependencies = ["bleak>=0.22.0"]
# ///
"""Verify HELLO/HELLO_ACK, BATTERY, and PING/PONG on Duvi eyewear."""

import argparse
import asyncio
import time

from duvi_client import add_common_args, connect_from_args, f


async def main() -> None:
    parser = argparse.ArgumentParser(description="Test Duvi HELLO, BATTERY, and PING/PONG.")
    add_common_args(parser)
    args = parser.parse_args()

    client = await connect_from_args(args)
    try:
        ack = await client.hello()
        assert len(ack["payload"]) >= 2, f"unexpected HELLO_ACK payload: {ack}"
        proto_ver = ack["payload"][0]
        caps = ack["payload"][1]
        print(f"PASS: {client.device_label} HELLO_ACK proto=v{proto_ver} caps=0x{caps:02x}")

        batt = await client.recv_type(f.BATTERY, timeout=3.0)
        pct = batt["payload"][0]
        assert 0 <= pct <= 100, f"invalid battery pct: {pct}"
        print(f"PASS: BATTERY {pct}%")

        t0 = time.perf_counter()
        await client.send(f.PING)
        pong = await client.recv_type(f.PONG, timeout=3.0)
        rtt_ms = (time.perf_counter() - t0) * 1000.0
        print(f"PASS: PONG seq={pong['seq']} rtt={rtt_ms:.1f} ms")
    finally:
        await client.close()


if __name__ == "__main__":
    asyncio.run(main())
