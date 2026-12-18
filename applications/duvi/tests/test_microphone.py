# /// script
# requires-python = ">=3.10,<3.14"
# dependencies = ["bleak>=0.22.0"]
# ///
"""Test Duvi microphone streaming (START_MIC -> MIC_DATA -> STOP_MIC)."""

import argparse
import asyncio
import math
import struct
import wave

from duvi_client import add_common_args, connect_from_args, f


async def main() -> None:
    parser = argparse.ArgumentParser(description="Test Duvi microphone capture.")
    add_common_args(parser)
    parser.add_argument("--seconds", type=float, default=1.5, help="Capture duration in seconds")
    parser.add_argument("--wav", default=None, help="Optional output WAV path (16 kHz mono)")
    args = parser.parse_args()

    client = await connect_from_args(args)
    pcm_chunks: list[bytes] = []
    try:
        await client.hello()
        await client.send(f.START_MIC)
        ack = await client.recv_type(f.ACK, timeout=3.0)
        print(f"PASS: START_MIC ACK (seq={ack['seq']})")

        deadline = asyncio.get_event_loop().time() + args.seconds
        while asyncio.get_event_loop().time() < deadline:
            try:
                msg = await client.recv(timeout=0.5)
            except asyncio.TimeoutError:
                continue
            if msg["type"] == f.MIC_DATA:
                pcm_chunks.append(msg["payload"])

        await client.send(f.STOP_MIC)
        await client.recv_type(f.ACK, timeout=3.0)

        raw_pcm = b"".join(pcm_chunks)
        n_samples = len(raw_pcm) // 2
        assert n_samples > 0, "FAILED: received 0 microphone samples"

        samples = struct.unpack(f"<{n_samples}h", raw_pcm[: n_samples * 2])
        rms = math.sqrt(sum(s * s for s in samples) / n_samples)
        peak = max(abs(s) for s in samples)
        print(
            f"PASS: received {len(pcm_chunks)} MIC_DATA packets "
            f"({n_samples} samples, {n_samples / 16000.0:.2f}s, rms={rms:.1f}, peak={peak})"
        )

        if args.wav:
            with wave.open(args.wav, "wb") as wf:
                wf.setnchannels(1)
                wf.setsampwidth(2)
                wf.setframerate(16000)
                wf.writeframes(raw_pcm[: n_samples * 2])
            print(f"Saved WAV to {args.wav}")
    finally:
        await client.close()


if __name__ == "__main__":
    asyncio.run(main())
