"""Audio feature extraction matching CMSIS-DSP on Halo Cortex-M55.

Window: 16000 samples (1.0 s @ 16 kHz)
Frame:  512 samples (32 ms), periodic Hann window, stride 320 samples (20 ms) -> 49 frames
Bins:   32 triangular mel filterbanks from 80 Hz to 7600 Hz
Output: (49, 32) float32 z-score normalized log-mel spectrogram
"""

import math
import numpy as np

SAMPLE_RATE = 16000
WINDOW_SAMPLES = 16000
FRAME_LEN = 512
FRAME_STEP = 320
NUM_FRAMES = (WINDOW_SAMPLES - FRAME_LEN) // FRAME_STEP + 1  # 49
NUM_FFT_BINS = FRAME_LEN // 2 + 1  # 257
NUM_MEL_BINS = 32
FMIN_HZ = 80.0
FMAX_HZ = 7600.0


def hz_to_mel(hz: float) -> float:
    return 2595.0 * math.log10(1.0 + hz / 700.0)


def mel_to_hz(mel: float) -> float:
    return 700.0 * (10.0 ** (mel / 2595.0) - 1.0)


def build_hann_window() -> np.ndarray:
    n = np.arange(FRAME_LEN, dtype=np.float32)
    return 0.5 * (1.0 - np.cos(2.0 * np.pi * n / FRAME_LEN)).astype(np.float32)


def build_mel_filterbank() -> np.ndarray:
    mel_min = hz_to_mel(FMIN_HZ)
    mel_max = hz_to_mel(FMAX_HZ)
    mels = np.linspace(mel_min, mel_max, NUM_MEL_BINS + 2)
    hzs = np.array([mel_to_hz(float(m)) for m in mels], dtype=np.float64)
    bins = np.floor((FRAME_LEN + 1) * hzs / SAMPLE_RATE).astype(np.int32)
    # Match exact C triangular interpolation on FFT bin frequencies:
    fb = np.zeros((NUM_MEL_BINS, NUM_FFT_BINS), dtype=np.float32)
    for m in range(NUM_MEL_BINS):
        left = int(bins[m])
        center = int(bins[m + 1])
        right = int(bins[m + 2])
        if center <= left:
            center = left + 1
        if right <= center:
            right = center + 1
        for k in range(max(0, left), min(NUM_FFT_BINS, center)):
            fb[m, k] = (k - left) / float(center - left)
        for k in range(max(0, center), min(NUM_FFT_BINS, right)):
            fb[m, k] = (right - k) / float(right - center)
    return fb


_HANN = build_hann_window()
_MEL_FB = build_mel_filterbank()


def extract_log_mel(pcm_int16: np.ndarray) -> np.ndarray:
    """Convert 16000 int16 PCM samples into (49, 32) normalized float32 log-mel."""
    x = np.asarray(pcm_int16, dtype=np.float32) / 32768.0
    if len(x) < WINDOW_SAMPLES:
        x = np.pad(x, (0, WINDOW_SAMPLES - len(x)))
    elif len(x) > WINDOW_SAMPLES:
        x = x[:WINDOW_SAMPLES]

    # Vectorized framing with per-frame DC removal (kills laptop mic DC bias cleanly)
    idx = np.arange(FRAME_LEN)[None, :] + np.arange(NUM_FRAMES)[:, None] * FRAME_STEP
    frames = x[idx]
    frames = frames - np.mean(frames, axis=1, keepdims=True)
    frames = frames * _HANN[None, :]
    spec = np.fft.rfft(frames, n=FRAME_LEN, axis=1)
    power = (spec.real ** 2 + spec.imag ** 2).astype(np.float32)
    mel_energies = power @ _MEL_FB.T
    log_mel = np.log(mel_energies + 1e-6).astype(np.float32)

    mean = float(np.mean(log_mel))
    std = float(np.std(log_mel))
    return ((log_mel - mean) / (std + 1e-5)).astype(np.float32)


def quantize_to_int8(feat_f32: np.ndarray, scale: float, zero_point: int) -> np.ndarray:
    q = np.round(feat_f32 / scale) + zero_point
    return np.clip(q, -128, 127).astype(np.int8)
