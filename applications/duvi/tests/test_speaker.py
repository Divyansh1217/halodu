# /// script
# requires-python = ">=3.10,<3.14"
# dependencies = ["bleak>=0.22.0"]
# ///
"""Test Duvi speaker playback (PLAY_START -> AUDIO_DATA -> PLAY_STOP -> PLAY_CLEAR)."""

import argparse
import asyncio
import math
import struct

from duvi_client import add_common_args, connect_from_args, f


def build_sine_pcm(freq_hz: float = 440.0, duration_s: float = 0.5, sample_rate: int = 16000) -> bytes:
    n = int(sample_rate * duration_s)
    samples = [int(6000 * math.sin(2.0 * math.pi * freq_hz * i / sample_rate)) for i in range(n)]
    return struct.pack(f"<{n}h", *samples)


async def main() -> None:
    parser = argparse.ArgumentParser(description="Test Duvi speaker playback.")
    add_common_args(parser)
    parser.add_argument("--freq", type=float, default=440.0, help="Test tone frequency in Hz")
    parser.add_argument("--seconds", type=float, default=0.5, help="Test tone duration in seconds")
    args = parser.parse_args()

    client = await connect_from_args(args)
    try:
        await client.hello()
        await client.send(f.PLAY_START)
        await client.recv_type(f.ACK, timeout=3.0)

        pcm = build_sine_pcm(freq_hz=args.freq, duration_s=args.seconds)
        chunk_bytes = 320
        sent = 0
        for off in range(0, len(pcm), chunk_bytes):
            await client.send(f.AUDIO_DATA, pcm[off : off + chunk_bytes])
            sent += 1
            await asyncio.sleep(0.01)

        await client.send(f.PLAY_STOP)
        await client.recv_type(f.ACK, timeout=3.0)
        await client.send(f.PLAY_CLEAR)
        await client.recv_type(f.ACK, timeout=3.0)
        print(f"PASS: streamed {sent} AUDIO_DATA chunks ({len(pcm)} bytes, {args.freq:.0f} Hz)")
    finally:
        await client.close()


if __name__ == "__main__":
    asyncio.run(main())
