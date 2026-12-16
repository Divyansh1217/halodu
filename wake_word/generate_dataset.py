"""Build multi-voice 'hello duvi' + hard-negative dataset using:
  1. https://voice.duvi.ai/v1/audio/speech (Kokoro-82M raw pcm_16000 across 9 voices)
  2. Any cached edge-tts MP3s already synthesized in data/raw_tts/

Holds out unseen voices ('swara', 'george' + unseen edge-tts val voices) purely
for validation and QEMU on-device inference tests.
"""

import concurrent.futures
import hashlib
from pathlib import Path
import wave

import av
import numpy as np
import requests
from scipy.signal import resample_poly

from features import SAMPLE_RATE, WINDOW_SAMPLES

BASE_DIR = Path(__file__).resolve().parent
RAW_DIR = BASE_DIR / "data" / "raw_tts"
KOKORO_DIR = BASE_DIR / "data" / "kokoro_pcm"
USER_VOICE_DIR = BASE_DIR / "data" / "user_voice"
FINETUNING_DIR = Path(r"C:\Users\divya\Desktop\digi\finetuning")
DATASET_PATH = BASE_DIR / "data" / "dataset_16k.npz"
KOKORO_URL = "https://voice.duvi.ai/v1/audio/speech"

KOKORO_TRAIN_VOICES = ["neerja", "priya", "prabhat", "madhur", "kabir", "adam", "heart"]
KOKORO_VAL_VOICES = ["swara", "george"]

POSITIVE_PHRASES = [
    "hello duvi",
    "Hello, Duvi!",
    "hello doovi",
    "hello doo vee",
]

HARD_NEGATIVE_PHRASES = [
    "hello",
    "hello there",
    "hello world",
    "hello device",
    "hello do we",
    "hello movie",
    "hello dave",
    "hello buddy",
    "duvi",
    "hey there",
    "hi everyone",
    "good morning",
    "do we have time",
    "how do we do this",
    "what is the weather",
    "take a photo now",
    "stop listening please",
    "can you hear me",
    "open the calendar",
    "yellow movie",
    "fellow newbie",
    "below zero",
    "tell me about today",
]


def decode_mp3_to_16k(mp3_path: Path) -> np.ndarray:
    container = av.open(str(mp3_path))
    resampler = av.AudioResampler(format="s16", layout="mono", rate=SAMPLE_RATE)
    chunks = []
    for frame in container.decode(audio=0):
        for resampled in resampler.resample(frame):
            chunks.append(resampled.to_ndarray().reshape(-1))
    container.close()
    if not chunks:
        return np.zeros(0, dtype=np.int16)
    return np.concatenate(chunks).astype(np.int16)


def trim_silence(pcm: np.ndarray, thresh: int = 280, frame_rms_thresh: float = 0.0) -> np.ndarray:
    if frame_rms_thresh > 0.0:
        # 20 ms frame-energy VAD avoids isolated clicks pulling long silent gaps into user clips
        step = 320
        n_frames = len(pcm) // step
        if n_frames == 0:
            return np.zeros(0, dtype=np.int16)
        frames = pcm[: n_frames * step].reshape(n_frames, step).astype(np.float32)
        rms = np.sqrt(np.mean((frames - frames.mean(axis=1, keepdims=True)) ** 2, axis=1))
        active = np.where(rms >= frame_rms_thresh)[0]
        if len(active) == 0:
            return np.zeros(0, dtype=np.int16)
        # Keep tightest cluster around the peak-energy frame (ignore isolated clicks > 0.35s away)
        peak_f = int(active[int(np.argmax(rms[active]))])
        left_f, right_f = peak_f, peak_f
        for f in range(peak_f - 1, -1, -1):
            if rms[f] >= frame_rms_thresh or (left_f - f <= 8 and np.any(rms[max(0, f - 4) : f + 1] >= frame_rms_thresh)):
                left_f = f
            else:
                break
        for f in range(peak_f + 1, n_frames):
            if rms[f] >= frame_rms_thresh or (f - right_f <= 8 and np.any(rms[f : min(n_frames, f + 5)] >= frame_rms_thresh)):
                right_f = f
            else:
                break
        start = max(0, (left_f - 2) * step)
        end = min(len(pcm), (right_f + 3) * step)
        return pcm[start:end]

    idx = np.where(np.abs(pcm) > thresh)[0]
    if len(idx) == 0:
        return pcm
    start = max(0, int(idx[0]) - 640)
    end = min(len(pcm), int(idx[-1]) + 960)
    return pcm[start:end]


def fetch_kokoro_clip(args) -> tuple[str, str, Path]:
    label_name, split, voice, text, speed = args
    key = hashlib.md5(f"{label_name}|{voice}|{text}|{speed}".encode()).hexdigest()[:12]
    out_pcm = KOKORO_DIR / f"{label_name}_{split}_{voice}_{key}.pcm"
    if not (out_pcm.exists() and out_pcm.stat().st_size > 1600):
        for attempt in range(3):
            try:
                r = requests.post(
                    KOKORO_URL,
                    json={
                        "model": "kokoro",
                        "input": text,
                        "voice": voice,
                        "response_format": "pcm_16000",
                        "speed": speed,
                        "stream": False,
                    },
                    timeout=20,
                )
                if r.status_code == 200 and len(r.content) > 1600:
                    out_pcm.write_bytes(r.content)
                    break
            except Exception as exc:
                if attempt == 2:
                    print(f"WARN kokoro failed ({voice} '{text}'): {exc}")
    return label_name, split, out_pcm


def generate_kokoro_clips() -> list[tuple[str, str, Path, str]]:
    KOKORO_DIR.mkdir(parents=True, exist_ok=True)
    jobs = []
    for voice in KOKORO_TRAIN_VOICES:
        for text in POSITIVE_PHRASES:
            for speed in (0.85, 0.95, 1.0, 1.08, 1.18):
                jobs.append(("hello_duvi", "train", voice, text, speed))
        for text in HARD_NEGATIVE_PHRASES:
            for speed in (0.92, 1.08):
                jobs.append(("other", "train", voice, text, speed))

    for voice in KOKORO_VAL_VOICES:
        for text in ("hello duvi", "hello doovi", "Hello, Duvi!"):
            for speed in (0.90, 1.0, 1.12):
                jobs.append(("hello_duvi", "val", voice, text, speed))
        for text in HARD_NEGATIVE_PHRASES:
            jobs.append(("other", "val", voice, text, 1.0))

    print(f"Fetching {len(jobs)} Kokoro pcm_16000 clips from {KOKORO_URL}...")
    results = []
    with concurrent.futures.ThreadPoolExecutor(max_workers=8) as pool:
        for job, res in zip(jobs, pool.map(fetch_kokoro_clip, jobs)):
            label_name, split, path = res
            if path.exists() and path.stat().st_size > 1600:
                results.append((label_name, split, path, job[2]))
    return results


def add_noise_reverb(rng: np.random.Generator, clip_f32: np.ndarray, add_reverb: bool) -> np.ndarray:
    x = clip_f32.copy()
    if add_reverb:
        d1 = int(rng.integers(120, 480))
        d2 = int(rng.integers(500, 1100))
        r = x.copy()
        if d1 < len(x):
            r[d1:] += float(rng.uniform(0.15, 0.35)) * x[:-d1]
        if d2 < len(x):
            r[d2:] += float(rng.uniform(0.05, 0.20)) * x[:-d2]
        x = r

    if rng.random() < 0.45:
        # Simulate laptop / eyewear mic bandpass + low-freq rumble before HPF
        t = np.arange(len(x), dtype=np.float32) / SAMPLE_RATE
        dc_rumble = float(rng.uniform(-0.04, 0.04)) + float(rng.uniform(0.0, 0.02)) * np.sin(2 * np.pi * 60.0 * t)
        # Gentle 1-pole low-pass to vary mic brightness
        alpha = float(rng.uniform(0.55, 0.95))
        if alpha < 0.92:
            y = np.empty_like(x)
            y[0] = x[0]
            for i in range(1, len(x)):
                y[i] = y[i - 1] + alpha * (x[i] - y[i - 1])
            x = y
        x = x + dc_rumble

    if rng.random() < 0.30:
        # Clean / quiet-room condition (matches raw mic or clean TTS without loud background noise)
        return x + rng.normal(0.0, 0.0005, size=len(x)).astype(np.float32)

    snr_db = float(rng.uniform(8.0, 32.0))
    noise = rng.normal(0.0, 1.0, size=len(x)).astype(np.float32)
    if rng.random() < 0.6:
        noise = np.cumsum(noise).astype(np.float32)
        noise -= np.mean(noise)
    sig_rms = float(np.sqrt(np.mean(x ** 2)) + 1e-6)
    noise_rms = float(np.sqrt(np.mean(noise ** 2)) + 1e-6)
    target_noise_rms = sig_rms / (10.0 ** (snr_db / 20.0))
    return x + noise * (target_noise_rms / noise_rms)


def decode_wav_16k(wav_path: Path) -> np.ndarray:
    with wave.open(str(wav_path), "rb") as wf:
        ch = wf.getnchannels()
        sr = wf.getframerate()
        pcm = np.frombuffer(wf.readframes(wf.getnframes()), dtype=np.int16)
    if ch > 1:
        pcm = pcm.reshape(-1, ch).mean(axis=1).astype(np.int16)
    if sr != SAMPLE_RATE and len(pcm) > 0:
        pcm = np.clip(resample_poly(pcm.astype(np.float32), SAMPLE_RATE, sr), -32768, 32767).astype(np.int16)
    return pcm


def place_in_1s_window(
    rng: np.random.Generator,
    speech: np.ndarray,
    real_mic: bool = False,
) -> np.ndarray:
    if rng.random() < (0.65 if real_mic else 0.55) and len(speech) > 800:
        up = int(rng.integers(90, 111)) if real_mic else int(rng.integers(92, 109))
        speech = resample_poly(speech, up, 100).astype(np.float32)

    out = np.zeros(WINDOW_SAMPLES, dtype=np.float32)
    if len(speech) >= WINDOW_SAMPLES:
        max_start = len(speech) - WINDOW_SAMPLES
        offset = int(rng.integers(0, max(1, max_start + 1)))
        out[:] = speech[offset : offset + WINDOW_SAMPLES]
    else:
        slack = WINDOW_SAMPLES - len(speech)
        pos = int(rng.integers(0, slack + 1))
        out[pos : pos + len(speech)] = speech

    peak = float(np.max(np.abs(out)) + 1e-6)
    gain = float(rng.uniform(0.10, 0.92) if real_mic else rng.uniform(0.18, 0.92))
    out = out * (gain / peak)
    if real_mic:
        # Preserve real microphone acoustics on ~55% of takes; augment lightly on the rest
        if rng.random() < 0.45:
            out = add_noise_reverb(rng, out, add_reverb=(rng.random() < 0.25))
    else:
        out = add_noise_reverb(rng, out, add_reverb=(rng.random() < 0.45))
    return np.clip(out * 32767.0, -32768, 32767).astype(np.int16)


def make_silence_or_noise(rng: np.random.Generator) -> np.ndarray:
    kind = int(rng.integers(0, 5))
    t = np.arange(WINDOW_SAMPLES, dtype=np.float32) / SAMPLE_RATE
    if kind == 0:
        # Pure digital zeros or ultra-low gated Intel-SST silence floor
        if rng.random() < 0.45:
            return np.zeros(WINDOW_SAMPLES, dtype=np.int16)
        x = rng.normal(0.0, float(rng.uniform(0.3, 4.0)), size=WINDOW_SAMPLES)
    elif kind == 1:
        x = rng.normal(0.0, float(rng.uniform(5.0, 260.0)), size=WINDOW_SAMPLES)
    elif kind == 2:
        f0 = 50.0 if rng.random() < 0.5 else 60.0
        amp = float(rng.uniform(30.0, 400.0))
        x = amp * np.sin(2 * np.pi * f0 * t) + 0.4 * amp * np.sin(2 * np.pi * 2 * f0 * t)
        x += rng.normal(0.0, float(rng.uniform(20.0, 180.0)), size=WINDOW_SAMPLES)
    elif kind == 3:
        raw = rng.normal(0.0, 1.0, size=WINDOW_SAMPLES)
        x = np.cumsum(raw)
        x -= np.mean(x)
        x = x / (np.std(x) + 1e-5) * float(rng.uniform(80.0, 900.0))
    else:
        x = rng.normal(0.0, 40.0, size=WINDOW_SAMPLES)
        pos = int(rng.integers(100, WINDOW_SAMPLES - 300))
        x[pos : pos + 200] += float(rng.uniform(1000.0, 14000.0)) * np.exp(-np.arange(200) / 25.0)
    return np.clip(x, -32768, 32767).astype(np.int16)


def load_finetuning_real_negatives() -> tuple[list[np.ndarray], list[np.ndarray]]:
    """Pull real Indian English, Hindi, and office chatter clips from C:\\Users\\divya\\Desktop\\digi\\finetuning."""
    train_negs, val_negs = [], []
    subdirs = ["audio_samples", "scratch/voxlock_audio", "scratch/voxlock_catalog_audio"]
    wav_files = []
    for sub in subdirs:
        p = FINETUNING_DIR / sub
        if p.exists():
            wav_files.extend(sorted(p.glob("*.wav")))

    for idx, wav in enumerate(wav_files):
        try:
            pcm = decode_wav_16k(wav)
            if len(pcm) < WINDOW_SAMPLES:
                continue
            target = val_negs if (idx % 7 == 0) else train_negs
            # Take up to 8 non-overlapping 1.0 s active windows per WAV file
            taken = 0
            for off in range(0, len(pcm) - WINDOW_SAMPLES + 1, WINDOW_SAMPLES):
                win = pcm[off : off + WINDOW_SAMPLES]
                rms = float(np.sqrt(np.mean(win.astype(np.float32) ** 2)))
                if rms >= 45.0:
                    target.append(win.astype(np.float32) / 32768.0)
                    taken += 1
                    if taken >= 8:
                        break
        except Exception:
            continue
    return train_negs, val_negs


def build_dataset(include_user: bool = True, user_fraction: float = 0.025):
    kokoro_items = generate_kokoro_clips()
    rng = np.random.default_rng(42)

    decoded = {"train": {"hello_duvi": [], "other": []}, "val": {"hello_duvi": [], "other": []}}
    qemu_pos = None
    qemu_neg = None

    # 1. Load Kokoro raw pcm_16000 clips
    for label_name, split, pcm_path, voice in kokoro_items:
        pcm = np.frombuffer(pcm_path.read_bytes(), dtype=np.int16)
        pcm = trim_silence(pcm)
        if len(pcm) < 2400:
            continue
        decoded[split][label_name].append(pcm.astype(np.float32) / 32768.0)
        if split == "val":
            w = np.zeros(WINDOW_SAMPLES, dtype=np.int16)
            take = min(len(pcm), WINDOW_SAMPLES)
            offset = (WINDOW_SAMPLES - take) // 2
            w[offset : offset + take] = pcm[:take]
            if label_name == "hello_duvi" and qemu_pos is None:
                qemu_pos = w
            if label_name == "other" and qemu_neg is None:
                qemu_neg = w

    # 2. Add cached edge-tts MP3s already in data/raw_tts/
    if RAW_DIR.exists():
        for mp3 in sorted(RAW_DIR.glob("*.mp3")):
            if mp3.stat().st_size < 300:
                continue
            name = mp3.name
            if name.startswith("hello_duvi_train_"):
                split, label_name = "train", "hello_duvi"
            elif name.startswith("hello_duvi_val_"):
                split, label_name = "val", "hello_duvi"
            elif name.startswith("other_train_"):
                split, label_name = "train", "other"
            elif name.startswith("other_val_"):
                split, label_name = "val", "other"
            else:
                continue
            try:
                pcm = trim_silence(decode_mp3_to_16k(mp3))
                if len(pcm) >= 2400:
                    decoded[split][label_name].append(pcm.astype(np.float32) / 32768.0)
            except Exception:
                continue

    # 2b. Add real conversational Indian/Hindi/office chatter negatives from finetuning/
    ft_train, ft_val = load_finetuning_real_negatives()
    decoded["train"]["other"].extend(ft_train)
    decoded["val"]["other"].extend(ft_val)

    # 3. Load any user-recorded voice samples in data/user_voice/
    user_pos = []
    if include_user and USER_VOICE_DIR.exists():
        for wav in sorted(USER_VOICE_DIR.glob("*.wav")):
            try:
                raw_pcm = decode_wav_16k(wav)
                pcm = trim_silence(raw_pcm, frame_rms_thresh=60.0)
                if len(pcm) < 6400:  # Reject clipped/partial fragments < 0.40 s
                    print(f"Skipping {wav.name}: voiced segment too short ({len(pcm)/SAMPLE_RATE:.2f}s)")
                    continue
                clip_f32 = pcm.astype(np.float32) / 32768.0
                if wav.name.startswith("neg_"):
                    decoded["train"]["other"].append(clip_f32)
                else:
                    user_pos.append(clip_f32)
            except Exception as exc:
                print(f"WARN user_voice load failed ({wav.name}): {exc}")

    print(
        f"Total base clips -> train: hello_duvi={len(decoded['train']['hello_duvi'])} (+{len(user_pos)} user mic takes), "
        f"other={len(decoded['train']['other'])} (incl {len(ft_train)} real office/Hindi clips); "
        f"val (unseen voices): hello_duvi={len(decoded['val']['hello_duvi'])}, other={len(decoded['val']['other'])} (incl {len(ft_val)} real clips)"
    )

    def make_split(split: str, n_pos: int, n_other: int, n_sil: int):
        xs, ys = [], []
        pos_pool = decoded[split]["hello_duvi"]
        neg_pool = decoded[split]["other"]
        n_user = int(n_pos * user_fraction) if (split == "train" and user_pos) else 0
        for i in range(n_user):
            xs.append(place_in_1s_window(rng, user_pos[i % len(user_pos)], real_mic=True))
            ys.append(2)
        for i in range(n_pos - n_user):
            xs.append(place_in_1s_window(rng, pos_pool[i % len(pos_pool)]))
            ys.append(2)

        # Include partial-word prefix/suffix crops of 'hello duvi' + edge-shifted negatives
        # so sliding windows containing only 'hello' or only 'duvi' never false-trigger.
        n_partial = int(n_other * 0.16)
        for i in range(n_partial):
            clip = pos_pool[i % len(pos_pool)]
            half = max(2400, int(len(clip) * rng.uniform(0.35, 0.48)))
            sub = clip[:half] if (i % 2 == 0) else clip[-half:]
            xs.append(place_in_1s_window(rng, sub))
            ys.append(1)

        for i in range(n_other - n_partial):
            xs.append(place_in_1s_window(rng, neg_pool[i % len(neg_pool)]))
            ys.append(1)
        for _ in range(n_sil):
            xs.append(make_silence_or_noise(rng))
            ys.append(0)
        order = rng.permutation(len(xs))
        return np.stack(xs)[order], np.array(ys, dtype=np.int32)[order]

    x_train, y_train = make_split("train", n_pos=2400, n_other=2400, n_sil=1200)
    x_val, y_val = make_split("val", n_pos=300, n_other=400, n_sil=150)

    np.savez_compressed(
        DATASET_PATH,
        x_train=x_train,
        y_train=y_train,
        x_val=x_val,
        y_val=y_val,
        qemu_pos=qemu_pos if qemu_pos is not None else np.zeros(WINDOW_SAMPLES, dtype=np.int16),
        qemu_neg=qemu_neg if qemu_neg is not None else np.zeros(WINDOW_SAMPLES, dtype=np.int16),
    )
    print(f"Saved dataset to {DATASET_PATH} (train={len(x_train)}, val={len(x_val)})")


if __name__ == "__main__":
    build_dataset()
