# /// script
# requires-python = ">=3.10,<3.14"
# dependencies = ["bleak>=0.22.0"]
# ///
"""Test Duvi camera capture (CAPTURE -> PHOTO_CHUNK -> PHOTO_END)."""

import argparse
import asyncio

from duvi_client import add_common_args, connect_from_args, f


async def main() -> None:
    parser = argparse.ArgumentParser(description="Test Duvi camera capture.")
    add_common_args(parser)
    parser.add_argument("--out", default=None, help="Optional output JPEG path")
    args = parser.parse_args()

    client = await connect_from_args(args)
    chunks: list[bytes] = []
    try:
        await client.hello()
        await client.send(f.CAPTURE)
        await client.recv_type(f.ACK, timeout=3.0)

        while True:
            msg = await client.recv(timeout=5.0)
            if msg["type"] == f.PHOTO_CHUNK:
                chunks.append(msg["payload"])
            elif msg["type"] == f.PHOTO_END:
                break

        photo = b"".join(chunks)
        assert len(photo) > 0, "FAILED: received empty photo"
        print(f"PASS: captured {len(photo)} bytes across {len(chunks)} PHOTO_CHUNK frames")

        if args.out:
            with open(args.out, "wb") as fp:
                fp.write(photo)
            print(f"Saved photo to {args.out}")
    finally:
        await client.close()


if __name__ == "__main__":
    asyncio.run(main())
