# /// script
# requires-python = ">=3.10,<3.14"
# dependencies = ["bleak>=0.22.0"]
# ///
"""Verify BATTERY reporting on Duvi eyewear."""

import argparse
import asyncio

from duvi_client import add_common_args, connect_from_args, f


async def main() -> None:
    parser = argparse.ArgumentParser(description="Test Duvi battery reporting.")
    add_common_args(parser)
    args = parser.parse_args()

    client = await connect_from_args(args)
    try:
        await client.hello()
        batt = await client.recv_type(f.BATTERY, timeout=4.0)
        pct = batt["payload"][0]
        assert 0 <= pct <= 100, f"battery percentage out of range: {pct}"
        print(f"PASS: {client.device_label} battery = {pct}%")
    finally:
        await client.close()


if __name__ == "__main__":
    asyncio.run(main())
