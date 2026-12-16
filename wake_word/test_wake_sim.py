"""End-to-end live streaming simulation for 'hello duvi' wake word:
  1. Streams real 20 ms (640-byte) 16 kHz PCM frames over TCP (127.0.0.1:7230)
     into Docker QEMU Cortex-M55 running Zephyr 3.6 + TFLite Micro + CMSIS-DSP.
  2. Verifies silence and unseen-voice negative speech ('hello world') do NOT trigger,
     while unseen-voice 'hello duvi' triggers EVENT_TAP('wake:hello_duvi') on QEMU,
     prompting the host to automatically send START_MIC -> ACK.
  3. Optional `--mic` mode streams your live laptop microphone directly into QEMU!
"""

import argparse
import asyncio
from collections import deque
import os
import re
import struct
import sys
from pathlib import Path

import numpy as np

BASE_DIR = Path(__file__).resolve().parent
MOCK_DIR = BASE_DIR.parent / "mock" if (BASE_DIR.parent / "mock").exists() else BASE_DIR.parent / "halo-firmware" / "mock"
sys.path.insert(0, str(MOCK_DIR))
import duvi_frames as f  # noqa: E402

HOST = os.environ.get("DUVI_QEMU_HOST", "127.0.0.1")
PORT = int(os.environ.get("DUVI_QEMU_PORT", "7230"))
BLOCK_SAMPLES = 320  # 20 ms @ 16 kHz


async def read_loop(reader: asyncio.StreamReader, inbox: asyncio.Queue, flow_ack: asyncio.Queue):
    try:
        while True:
            hdr = await reader.readexactly(2)
            (pkt_len,) = struct.unpack("<H", hdr)
            wire = await reader.readexactly(pkt_len)
            if wire and wire[0] == 0xF5:
                evaluated = wire[1] if len(wire) >= 2 else 0
                pct = wire[2] if len(wire) >= 3 else 0
                trig = wire[3] if len(wire) >= 4 else 0
                await flow_ack.put((evaluated, pct, trig))
            else:
                await inbox.put(wire)
    except (asyncio.IncompleteReadError, asyncio.CancelledError):
        return


async def send_pkt(writer: asyncio.StreamWriter, payload: bytes):
    writer.write(struct.pack("<H", len(payload)) + payload)
    await writer.drain()


async def stream_pcm_to_qemu(writer: asyncio.StreamWriter, flow_ack: asyncio.Queue, pcm_int16: np.ndarray):
    pcm_bytes = np.asarray(pcm_int16, dtype="<i2").tobytes()
    step = BLOCK_SAMPLES * 2  # 640 bytes = 20 ms
    for off in range(0, len(pcm_bytes), step):
        chunk = pcm_bytes[off : off + step]
        if len(chunk) < 2:
            break
        await send_pkt(writer, b"\xF3" + chunk)
        await asyncio.wait_for(flow_ack.get(), timeout=10.0)


async def wait_frame(inbox: asyncio.Queue, timeout: float = 3.0) -> dict:
    wire = await asyncio.wait_for(inbox.get(), timeout=timeout)
    assert wire[:1] == b"\x01", f"missing 0x01 marker: {wire!r}"
    return f.decode(wire[1:])


def load_test_clips() -> tuple[np.ndarray, np.ndarray]:
    npz_path = BASE_DIR / "data" / "dataset_16k.npz"
    if npz_path.exists():
        ds = np.load(npz_path)
        return ds["qemu_neg"], ds["qemu_pos"]

    hdr_candidates = [
        BASE_DIR.parent / "applications" / "duvi" / "src" / "wake_test_samples.h",
        BASE_DIR.parent / "halo-firmware" / "applications" / "duvi" / "src" / "wake_test_samples.h",
    ]
    hdr_path = next((p for p in hdr_candidates if p.exists()), None)
    if hdr_path is None:
        raise FileNotFoundError("Neither data/dataset_16k.npz nor wake_test_samples.h was found.")
    txt = hdr_path.read_text(encoding="utf-8")

    def _extract_array(name: str) -> np.ndarray:
        m = re.search(rf"{name}\[\d+\]\s*=\s*\{{(.*?)\}};", txt, flags=re.S)
        assert m, f"missing array {name} in {hdr_path}"
        return np.array([int(v) for v in re.findall(r"-?\d+", m.group(1))], dtype=np.int16)

    return _extract_array("g_test_pcm_negative"), _extract_array("g_test_pcm_hello_duvi")


async def run_automated_stream_test():
    silence_clip = np.zeros(16000, dtype=np.int16)
    neg_clip, pos_clip = load_test_clips()  # Unseen voice negative ('hello') and positive ('hello duvi')

    reader, writer = await asyncio.open_connection(HOST, PORT)
    inbox = asyncio.Queue()
    flow_ack = asyncio.Queue()
    rx_task = asyncio.create_task(read_loop(reader, inbox, flow_ack))

    try:
        # 1. Reset wake-word rolling buffer & say HELLO
        await send_pkt(writer, b"\xF4")
        await send_pkt(writer, b"\x01" + f.encode(f.HELLO, 1, b"\x01\x07DUVI0001\x00\x00\x00\x00"))
        hello_ack = await wait_frame(inbox)
        assert hello_ack["type"] == f.HELLO_ACK
        bat = await wait_frame(inbox)
        assert bat["type"] == f.BATTERY
        print("PASS: Connected to QEMU Cortex-M55 (HELLO_ACK + BATTERY)")

        # 2. Stream 1.0 s ambient silence -> expect NO wake trigger
        await stream_pcm_to_qemu(writer, flow_ack, silence_clip)
        await asyncio.sleep(0.1)
        assert inbox.empty(), f"unexpected wake on silence: {inbox.get_nowait()}"
        print("PASS: Streamed 1.0s silence -> 0 false triggers on QEMU TFLite Micro")

        # 3. Stream 1.0 s unseen-voice hard negative ('hello') -> expect NO false wake
        await stream_pcm_to_qemu(writer, flow_ack, neg_clip)
        await asyncio.sleep(0.1)
        assert inbox.empty(), f"false wake on negative clip: {inbox.get_nowait()}"
        print("PASS: Streamed unseen negative ('hello') -> 0 false triggers on QEMU")

        # 4. Stream unseen-voice 'hello duvi' -> expect EVENT_TAP('wake:hello_duvi') -> START_MIC
        await stream_pcm_to_qemu(writer, flow_ack, pos_clip)
        wake_evt = await wait_frame(inbox, timeout=5.0)
        assert wake_evt["type"] == f.EVENT_TAP, f"expected EVENT_TAP, got {wake_evt}"
        assert wake_evt["payload"] == b"wake:hello_duvi", f"bad payload: {wake_evt}"
        print("PASS: QEMU Cortex-M55 detected 'hello duvi' -> emitted EVENT_TAP('wake:hello_duvi')")

        # Host auto-activates mic stream upon wake
        await send_pkt(writer, b"\x01" + f.encode(f.START_MIC, 2, b""))
        mic_ack = await wait_frame(inbox)
        assert mic_ack["type"] == f.ACK and mic_ack["seq"] == 2
        print("PASS: Host sent START_MIC -> QEMU ACK (voice session activated)")
        print("\nALL LIVE WAKE-WORD QEMU STREAMING TESTS PASSED")
    finally:
        rx_task.cancel()
        writer.close()
        try:
            await writer.wait_closed()
        except Exception:
            pass


async def run_live_mic(device: int | None = None):
    import sounddevice as sd

    loop = asyncio.get_running_loop()
    pcm_buf: deque[np.ndarray] = deque(maxlen=400)
    data_ready = asyncio.Event()
    state = {"rms": 0.0, "peak_rms": 0.0, "pct": 0, "voice_hold": 0, "speech_frames_left": 0}

    def _enqueue_pcm(blk: np.ndarray):
        rms = float(np.sqrt(np.mean(blk.astype(np.float32) ** 2)))
        state["rms"] = rms
        state["peak_rms"] = max(rms, state["peak_rms"] * 0.90)
        if rms >= 60.0:
            state["voice_hold"] = 65  # Keep 1.3 s speech + tail
            state["speech_frames_left"] = len(pcm_buf) + 65
        elif state["voice_hold"] > 0:
            state["voice_hold"] -= 1

        # Only trim pre-roll silence when NO unread speech is sitting in pcm_buf
        if state["speech_frames_left"] == 0 and len(pcm_buf) >= 50:
            pcm_buf.popleft()
        pcm_buf.append(blk)
        data_ready.set()

    def audio_cb(indata, frames, time_info, status):
        if not loop.is_closed():
            try:
                loop.call_soon_threadsafe(_enqueue_pcm, indata.copy().reshape(-1))
            except RuntimeError:
                pass

    reader, writer = await asyncio.open_connection(HOST, PORT)
    inbox = asyncio.Queue()
    flow_ack = asyncio.Queue()
    rx_task = asyncio.create_task(read_loop(reader, inbox, flow_ack))
    await send_pkt(writer, b"\xF4")
    await send_pkt(writer, b"\x01" + f.encode(f.HELLO, 1, b"\x01\x07DUVI0001\x00\x00\x00\x00"))
    await wait_frame(inbox)
    await wait_frame(inbox)

    dev_idx = device if device is not None else sd.default.device[0]
    dev_name = sd.query_devices(dev_idx)["name"]
    print(f"Mic: [{dev_idx}] {dev_name}")
    print("Streaming 16 kHz PCM into QEMU Cortex-M55. Say 'Hello Duvi' (Ctrl+C to stop)...")

    def _play_wake_ding():
        t = np.arange(int(0.11 * 16000), dtype=np.float32) / 16000.0
        env = np.exp(-t * 28.0) * np.minimum(1.0, t / 0.008)
        tone = 0.25 * env * (0.65 * np.sin(2.0 * np.pi * 880.0 * t) + 0.35 * np.sin(2.0 * np.pi * 1318.5 * t))
        try:
            sd.play(tone, samplerate=16000, blocking=False)
        except Exception:
            pass

    async def recv_events():
        seq = 10
        while True:
            evt = await wait_frame(inbox, timeout=3600.0)
            if evt["type"] == f.EVENT_TAP and evt["payload"] == b"wake:hello_duvi":
                _play_wake_ding()
                print("\n>>> WAKE DETECTED BY HALO ZEPHYR OS: 'hello duvi' [ding!] -> activating START_MIC!", flush=True)
                seq += 1
                await send_pkt(writer, b"\x01" + f.encode(f.START_MIC, seq, b""))
            elif evt["type"] == f.ACK:
                print(f">>> Voice stream active (ACK seq={evt['seq']})", flush=True)
            elif evt["type"] == f.STATE and evt["payload"] == b"\x00":
                print("\n<<< Mic silence timeout (5s) -> returned to IDLE (listening for 'Hello Duvi')", flush=True)

    async def meter_loop():
        while True:
            pct = state["pct"]
            bars = "#" * int(pct // 10)
            print(
                f"\r[MIC] rms={state['rms']:4.0f} pk={state['peak_rms']:4.0f} | p={pct:3d}% [{bars:<10}] q={len(pcm_buf):3d}   ",
                end="",
                flush=True,
            )
            await asyncio.sleep(0.15)

    evt_task = asyncio.create_task(recv_events())
    meter_task = asyncio.create_task(meter_loop())
    with sd.InputStream(device=dev_idx, samplerate=16000, channels=1, dtype="int16", blocksize=320, callback=audio_cb):
        try:
            while True:
                if not pcm_buf:
                    data_ready.clear()
                    await data_ready.wait()
                blk = pcm_buf.popleft()
                if state["speech_frames_left"] > 0:
                    state["speech_frames_left"] -= 1
                await send_pkt(writer, b"\xF3" + np.asarray(blk, dtype="<i2").tobytes())
                evaluated, pct, trig = await asyncio.wait_for(flow_ack.get(), timeout=15.0)
                if evaluated:
                    state["pct"] = pct
        except (KeyboardInterrupt, asyncio.CancelledError):
            pass
    meter_task.cancel()
    evt_task.cancel()
    rx_task.cancel()
    writer.close()


if __name__ == "__main__":
    p = argparse.ArgumentParser()
    p.add_argument("--mic", action="store_true", help="Stream live laptop microphone into QEMU")
    p.add_argument("--device", type=int, default=None, help="Sounddevice input device index (for --mic)")
    args = p.parse_args()
    asyncio.run(run_live_mic(device=args.device) if args.mic else run_automated_stream_test())
