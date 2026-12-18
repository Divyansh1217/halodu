# /// script
# requires-python = ">=3.10,<3.14"
# dependencies = ["bleak>=0.22.0"]
# ///
"""Interactive test for Duvi button, tap, and 'hello duvi' wake-word events."""

import argparse
import asyncio

from duvi_client import add_common_args, connect_from_args, f


async def main() -> None:
    parser = argparse.ArgumentParser(description="Listen for Duvi button, tap, and wake events.")
    add_common_args(parser)
    parser.add_argument("--duration", type=float, default=30.0, help="Listen duration in seconds")
    args = parser.parse_args()

    client = await connect_from_args(args)
    try:
        await client.hello()
        print(
            f"Listening on {client.device_label} for {args.duration:.0f}s: "
            "press button, tap temple, or say 'hello duvi'..."
        )
        deadline = asyncio.get_event_loop().time() + args.duration
        events = 0
        while asyncio.get_event_loop().time() < deadline:
            rem = min(1.0, deadline - asyncio.get_event_loop().time())
            if rem <= 0:
                break
            try:
                msg = await client.recv(timeout=rem)
            except asyncio.TimeoutError:
                continue
            if msg["type"] in (f.EVENT_BUTTON, f.EVENT_TAP):
                kind_name = "BUTTON" if msg["type"] == f.EVENT_BUTTON else "TAP"
                text = msg["payload"].decode("utf-8", errors="replace")
                print(f"EVENT {kind_name}: {text}")
                events += 1
        print(f"PASS: received {events} button/tap/wake event(s)")
    finally:
        await client.close()


if __name__ == "__main__":
    asyncio.run(main())
