r"""Interactive 2-to-4 sample voice enrollment + automatic wake-word fine-tuning.

Usage:
  1. Run:  .\.venv\Scripts\python.exe enroll_voice.py
  2. Press Enter and say "Hello Duvi" 2 to 4 times (default 3 takes).
  3. Automatically mixes your mic recordings with the multi-voice dataset,
     retrains + INT8 quantizes + Arm Vela compiles the model, updates
     applications/duvi/src/wake_word_model.h, restarts duvi_qemu on port 7230,
     and rebuilds duvi.signed.bin for real Halo glasses.
"""

import argparse
import os
from pathlib import Path
import subprocess
import sys
import time
import wave

import numpy as np
import tensorflow as tf

from features import SAMPLE_RATE, WINDOW_SAMPLES, extract_log_mel, quantize_to_int8
import generate_dataset
import train_model

BASE_DIR = Path(__file__).resolve().parent
USER_VOICE_DIR = BASE_DIR / "data" / "user_voice"
INT8_MODEL = BASE_DIR / "artifacts" / "hello_duvi_int8.tflite"
HALO_FIRMWARE_DIR = (
    BASE_DIR.parent
    if (BASE_DIR.parent / "applications" / "duvi").exists()
    else BASE_DIR.parent / "halo-firmware"
)
QEMU_IMAGE = "ghcr.io/brilliantlabsar/halo-firmware-ci:latest"


def save_wav_16k(path: Path, pcm: np.ndarray) -> None:
    """Save 16 kHz mono int16 PCM to WAV."""
    path.parent.mkdir(parents=True, exist_ok=True)
    with wave.open(str(path), "wb") as wf:
        wf.setnchannels(1)
        wf.setsampwidth(2)
        wf.setframerate(SAMPLE_RATE)
        wf.writeframes(np.asarray(pcm, dtype="<i2").tobytes())


def load_wav_16k(path: Path) -> np.ndarray:
    """Load mono int16 PCM from a 16 kHz WAV file."""
    with wave.open(str(path), "rb") as wf:
        return np.frombuffer(wf.readframes(wf.getnframes()), dtype=np.int16)


def score_clip_sliding(tflite_path: Path, pcm: np.ndarray) -> float:
    """Return max p(hello_duvi) across 200 ms sliding windows (matches C++ wake_word.cc)."""
    if not tflite_path.exists():
        return 0.0

    interp = tf.lite.Interpreter(model_path=str(tflite_path))
    interp.allocate_tensors()
    in_det = interp.get_input_details()[0]
    out_det = interp.get_output_details()[0]
    in_scale, in_zp = in_det["quantization"]
    out_scale, out_zp = out_det["quantization"]

    best_prob = 0.0
    if len(pcm) < WINDOW_SAMPLES:
        pad = np.zeros(WINDOW_SAMPLES, dtype=np.int16)
        offset = (WINDOW_SAMPLES - len(pcm)) // 2
        pad[offset : offset + len(pcm)] = pcm
        windows = [pad]
    else:
        stride = 3200  # 200 ms
        windows = [pcm[i : i + WINDOW_SAMPLES] for i in range(0, len(pcm) - WINDOW_SAMPLES + 1, stride)]

    for win in windows:
        feats = extract_log_mel(win)[None, :, :, None]
        q_in = quantize_to_int8(feats, in_scale, in_zp)
        interp.set_tensor(in_det["index"], q_in)
        interp.invoke()
        q_out = interp.get_tensor(out_det["index"])[0]
        probs = (q_out.astype(np.float32) - out_zp) * out_scale
        best_prob = max(best_prob, float(probs[2]))
    return best_prob


def record_takes(takes: int, device: int | None, duration_s: float) -> list[Path]:
    """Interactively capture 2 to 4 speech-triggered takes of 'Hello Duvi'."""
    from collections import deque
    import queue
    import sounddevice as sd

    dev_idx = device if device is not None else sd.default.device[0]
    dev_name = sd.query_devices(dev_idx)["name"]
    print(f"Using Mic [{dev_idx}]: {dev_name}")
    print(f"We will capture {takes} takes of 'Hello Duvi' (auto-detects when you start speaking).")
    print("Tip: Try slightly natural variations (normal, slightly closer/quieter, crisp).\n")

    USER_VOICE_DIR.mkdir(parents=True, exist_ok=True)
    for old in USER_VOICE_DIR.glob("take_*.wav"):
        old.unlink()

    saved: list[Path] = []
    block_size = 320  # 20 ms
    pre_roll_blocks = 12  # 240 ms pre-roll
    post_blocks = max(55, int((duration_s * SAMPLE_RATE) / block_size))  # >= 1.1s after onset

    for idx in range(1, takes + 1):
        while True:
            input(f"[Take {idx}/{takes}] Press ENTER, then say 'Hello Duvi' at your own pace... ")
            q: queue.Queue = queue.Queue()
            with sd.InputStream(
                device=dev_idx,
                samplerate=SAMPLE_RATE,
                channels=1,
                dtype="int16",
                blocksize=block_size,
                callback=lambda indata, frames, ti, st: q.put(indata.copy().reshape(-1)),
            ):
                print("  Listening for voice...", end="", flush=True)
                pre: deque[np.ndarray] = deque(maxlen=pre_roll_blocks)
                captured: list[np.ndarray] = []
                triggered = False
                deadline = time.monotonic() + 8.0
                while time.monotonic() < deadline:
                    try:
                        blk = q.get(timeout=0.2)
                    except queue.Empty:
                        continue
                    rms = float(np.sqrt(np.mean(blk.astype(np.float32) ** 2)))
                    if not triggered:
                        pre.append(blk)
                        if rms >= 70.0:
                            triggered = True
                            captured.extend(pre)
                            print(" recording...", end="", flush=True)
                    else:
                        captured.append(blk)
                        if len(captured) >= pre_roll_blocks + post_blocks:
                            break

            if not captured:
                print(" timed out waiting for speech — let's retry.")
                continue

            pcm = np.concatenate(captured)
            trimmed = generate_dataset.trim_silence(pcm, frame_rms_thresh=60.0)
            voiced_s = len(trimmed) / SAMPLE_RATE
            rms = float(np.sqrt(np.mean(trimmed.astype(np.float32) ** 2))) if len(trimmed) else 0.0
            peak = int(np.max(np.abs(trimmed))) if len(trimmed) else 0
            score = score_clip_sliding(INT8_MODEL, pcm)
            print(f" done! (voiced={voiced_s:.2f}s, rms={rms:.0f}, peak={peak}, current model p={score*100:.1f}%)")

            if voiced_s < 0.42 or peak < 250 or rms < 25.0:
                ans = input("  Clip was cut short or too quiet — retry this take? [Y/n]: ").strip().lower()
                if ans in ("", "y", "yes"):
                    continue

            out_path = USER_VOICE_DIR / f"take_{idx:02d}.wav"
            save_wav_16k(out_path, pcm)
            saved.append(out_path)
            break

    return saved


def rebuild_and_restart_firmware() -> None:
    """Rebuild QEMU simulation ELF, restart duvi_qemu, and rebuild Halo duvi.signed.bin."""
    fw_path = str(HALO_FIRMWARE_DIR)
    print("\n[Firmware 1/3] Rebuilding QEMU Cortex-M55 Zephyr OS (mps3_an547)...")
    subprocess.run(
        [
            "docker",
            "run",
            "--rm",
            "-e",
            "CMAKE_BUILD_PARALLEL_LEVEL=4",
            "-v",
            f"{fw_path}:/work",
            QEMU_IMAGE,
            "bash",
            "-c",
            "cd /opt/workspace && west build -b mps3_an547 /work/applications/duvi -d /tmp/build_sim -p "
            "&& mkdir -p /work/build_sim && cp /tmp/build_sim/zephyr/zephyr.elf /work/build_sim/zephyr.elf",
        ],
        check=True,
    )

    print("\n[Firmware 2/3] Restarting duvi_qemu on 127.0.0.1:7230 with personalized model...")
    subprocess.run(["docker", "rm", "-f", "duvi_qemu"], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    subprocess.run(
        [
            "docker",
            "run",
            "-d",
            "--name",
            "duvi_qemu",
            "-p",
            "7230:7230",
            "-v",
            f"{fw_path}:/work",
            QEMU_IMAGE,
            "/opt/toolchains/zephyr-sdk-0.16.8/sysroots/x86_64-pokysdk-linux/usr/bin/qemu-system-arm",
            "-cpu",
            "cortex-m55",
            "-machine",
            "mps3-an547",
            "-nographic",
            "-monitor",
            "none",
            "-icount",
            "shift=7,align=off,sleep=off",
            "-rtc",
            "clock=vm",
            "-serial",
            "stdio",
            "-serial",
            "tcp::7230,server,nowait",
            "-kernel",
            "/work/build_sim/zephyr.elf",
        ],
        check=True,
    )

    # Wait briefly for boot self-tests to print PASS
    for _ in range(25):
        time.sleep(1.0)
        logs = subprocess.run(["docker", "logs", "duvi_qemu"], capture_output=True, text=True).stdout
        if "ALL DUVI OS VIRTUAL TESTS PASSED" in logs:
            print("  duvi_qemu booted & self-tests passed! Port 7230 is live.")
            break

    print("\n[Firmware 3/3] Rebuilding signed Halo Ethos-U55 firmware (duvi.signed.bin)...")
    subprocess.run(
        [
            "docker",
            "run",
            "--rm",
            "-e",
            "CMAKE_BUILD_PARALLEL_LEVEL=4",
            "-v",
            f"{fw_path}:/work",
            QEMU_IMAGE,
            "bash",
            "-c",
            "cd /opt/workspace && west build --sysbuild -b halo /work/applications/duvi -d /tmp/build_halo -p "
            "&& cp /tmp/build_halo/duvi/zephyr/zephyr.signed.bin /work/duvi.signed.bin",
        ],
        check=True,
    )
    print(f"Updated {HALO_FIRMWARE_DIR / 'duvi.signed.bin'}")


def main() -> None:
    parser = argparse.ArgumentParser(description="Record 2-4 'Hello Duvi' samples and fine-tune the wake-word model.")
    parser.add_argument("--takes", type=int, default=3, help="Number of 'Hello Duvi' takes to record (2 to 4, default 3)")
    parser.add_argument("--duration", type=float, default=1.4, help="Capture length after voice onset in seconds (default 1.4)")
    parser.add_argument("--device", type=int, default=None, help="Sounddevice microphone index")
    parser.add_argument("--retrain-only", action="store_true", help="Skip recording; fine-tune from existing data/user_voice/*.wav")
    parser.add_argument("--no-retrain", action="store_true", help="Record takes only without retraining")
    parser.add_argument("--skip-firmware", action="store_true", help="Skip Docker QEMU / Halo firmware rebuild")
    args = parser.parse_args()

    if not 2 <= args.takes <= 4 and not args.retrain_only:
        parser.error("--takes must be between 2 and 4")

    if args.retrain_only:
        takes_paths = sorted(USER_VOICE_DIR.glob("take_*.wav"))
        if not takes_paths:
            print(f"No takes found in {USER_VOICE_DIR}. Run without --retrain-only first.")
            sys.exit(1)
    else:
        takes_paths = record_takes(args.takes, args.device, args.duration)

    before_scores = {p.name: score_clip_sliding(INT8_MODEL, load_wav_16k(p)) for p in takes_paths}

    if args.no_retrain:
        print("\nSaved recordings (skipping retrain as requested).")
        return

    print("\n[1/2] Rebuilding dataset (mixing your voice takes + multi-voice Kokoro/Edge TTS)...")
    generate_dataset.build_dataset()

    print("\n[2/2] Fine-tuning from base_model.keras (low LR + early stopping), quantizing INT8, compiling Arm Vela...")
    train_model.train_pipeline(finetune=True)

    print("\n=== Voice Fine-Tuning Comparison (Your Recorded Takes) ===")
    for p in takes_paths:
        after = score_clip_sliding(INT8_MODEL, load_wav_16k(p))
        before = before_scores.get(p.name, 0.0)
        print(f"  {p.name}: before={before*100:5.1f}%  ->  after={after*100:5.1f}%")

    if not args.skip_firmware:
        try:
            rebuild_and_restart_firmware()
        except (FileNotFoundError, subprocess.CalledProcessError) as exc:
            print(f"\nWARN: Firmware rebuild skipped/failed ({exc}).")
            print("You can still check Docker Desktop is running and re-run with --retrain-only.")
            sys.exit(1)

    print("\nDone! Run live mic test now:")
    print(r"  .\.venv\Scripts\python.exe test_wake_sim.py --mic")


if __name__ == "__main__":
    os.chdir(BASE_DIR)
    main()
