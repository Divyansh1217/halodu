"""Train microWakeWord-style MixedNet ('hello duvi') distilled from OpenWakeWord's
pretrained Google Speech Embedding, save base checkpoint (base_model.keras),
support low-LR fine-tuning (--finetune) on user mic takes without overfitting,
quantize INT8, compile with Arm Vela (ethos-u55-128), and export wake_word_model.h.
"""

import argparse
import subprocess
import sys
from pathlib import Path

import numpy as np
import tensorflow as tf

from features import NUM_FRAMES, NUM_MEL_BINS, extract_log_mel, quantize_to_int8
import generate_dataset

BASE_DIR = Path(__file__).resolve().parent
DATASET_PATH = BASE_DIR / "data" / "dataset_16k.npz"
OWW_MEL_PATH = BASE_DIR / "data" / "oww_check" / "melspectrogram.tflite"
OWW_EMB_PATH = BASE_DIR / "data" / "oww_check" / "embedding_model.tflite"
OUT_DIR = BASE_DIR / "artifacts"
BASE_CKPT_PATH = OUT_DIR / "base_model.keras"
HALO_DUVI_SRC = (
    BASE_DIR.parent / "applications" / "duvi" / "src"
    if (BASE_DIR.parent / "applications" / "duvi" / "src").exists()
    else BASE_DIR.parent / "halo-firmware" / "applications" / "duvi" / "src"
)


def extract_split(x_pcm: np.ndarray) -> np.ndarray:
    feats = np.empty((len(x_pcm), NUM_FRAMES, NUM_MEL_BINS, 1), dtype=np.float32)
    for i in range(len(x_pcm)):
        feats[i, :, :, 0] = extract_log_mel(x_pcm[i])
    return feats


def compute_oww_teacher_embeddings(x_pcm: np.ndarray) -> np.ndarray | None:
    """Compute frozen 96-dim OpenWakeWord speech embeddings as distillation targets."""
    if not (OWW_MEL_PATH.exists() and OWW_EMB_PATH.exists()):
        return None
    mel_i = tf.lite.Interpreter(model_path=str(OWW_MEL_PATH))
    emb_i = tf.lite.Interpreter(model_path=str(OWW_EMB_PATH))
    emb_i.allocate_tensors()
    emb_in = emb_i.get_input_details()[0]["index"]
    emb_out = emb_i.get_output_details()[0]["index"]

    out = np.empty((len(x_pcm), 96), dtype=np.float32)
    mel_i.resize_tensor_input(mel_i.get_input_details()[0]["index"], [1, len(x_pcm[0])])
    mel_i.allocate_tensors()
    mel_in = mel_i.get_input_details()[0]["index"]
    mel_out = mel_i.get_output_details()[0]["index"]

    for idx in range(len(x_pcm)):
        mel_i.set_tensor(mel_in, x_pcm[idx].astype(np.float32)[None, :])
        mel_i.invoke()
        m = mel_i.get_tensor(mel_out)[0, 0] / 10.0 + 2.0  # (97, 32)
        # Center 76 frames (~0.8s active region inside 1.0s clip)
        start = max(0, (len(m) - 76) // 2)
        chunk = m[start : start + 76]
        if len(chunk) < 76:
            pad = np.zeros((76, 32), dtype=np.float32)
            pad[: len(chunk)] = chunk
            chunk = pad
        emb_i.set_tensor(emb_in, chunk[None, :, :, None])
        emb_i.invoke()
        v = emb_i.get_tensor(emb_out)[0, 0, 0]
        norm = float(np.linalg.norm(v)) + 1e-8
        out[idx] = v / norm
    return out


def build_microwake_mixednet(batch_size=None, include_distill: bool = False) -> tf.keras.Model:
    """microWakeWord-inspired temporal MixConv + DS-CNN compatible 100% with Ethos-U55 NPU."""
    if batch_size is None:
        inp = tf.keras.Input(shape=(NUM_FRAMES, NUM_MEL_BINS, 1), name="log_mel")
    else:
        inp = tf.keras.Input(batch_shape=(batch_size, NUM_FRAMES, NUM_MEL_BINS, 1), name="log_mel")

    # Initial strided conv reduces frequency & time before temporal MixConv stack
    x = tf.keras.layers.Conv2D(32, (3, 3), strides=(2, 2), padding="same", use_bias=False)(inp)
    x = tf.keras.layers.BatchNormalization()(x)
    x = tf.keras.layers.ReLU()(x)

    def mixconv_block(t, filters: int, time_kernel: int, stride: tuple[int, int]):
        t = tf.keras.layers.DepthwiseConv2D((time_kernel, 3), strides=stride, padding="same", use_bias=False)(t)
        t = tf.keras.layers.BatchNormalization()(t)
        t = tf.keras.layers.ReLU()(t)
        t = tf.keras.layers.Conv2D(filters, (1, 1), padding="same", use_bias=False)(t)
        t = tf.keras.layers.BatchNormalization()(t)
        t = tf.keras.layers.ReLU()(t)
        return t

    # Temporal receptive fields scaled for 1.0s phrase while keeping 100% Ethos-U55 ops
    x = mixconv_block(x, 64, time_kernel=5, stride=(2, 2))   # -> (13, 8, 64)
    x = mixconv_block(x, 96, time_kernel=7, stride=(2, 2))   # -> (7, 4, 96)
    x = mixconv_block(x, 128, time_kernel=9, stride=(1, 1))  # -> (7, 4, 128)

    # Coarse 3x2 time-frequency pooling ((7,4)->(3,2)) preserves 'hello'->'duvi' order + low/high bands
    feat = tf.keras.layers.AveragePooling2D(pool_size=(2, 2), strides=(2, 2))(x)  # -> (3, 2, 128)
    feat = tf.keras.layers.DepthwiseConv2D((3, 2), padding="valid", use_bias=False)(feat)
    feat = tf.keras.layers.BatchNormalization()(feat)
    feat = tf.keras.layers.ReLU()(feat)
    feat = tf.keras.layers.Reshape((128,))(feat)
    drop = tf.keras.layers.Dropout(0.30)(feat)
    probs = tf.keras.layers.Dense(3, activation="softmax", name="probs")(drop)

    if include_distill:
        proj = tf.keras.layers.Dense(96, use_bias=False, name="oww_proj")(feat)
        emb_norm = tf.keras.layers.Lambda(lambda z: tf.math.l2_normalize(z, axis=-1), name="emb_norm")(proj)
        return tf.keras.Model(inp, {"probs": probs, "emb_norm": emb_norm}, name="hello_duvi_mixednet_train")
    return tf.keras.Model(inp, probs, name="hello_duvi_mixednet")


def spec_augment(x_batch: np.ndarray, rng: np.random.Generator) -> np.ndarray:
    out = x_batch.copy()
    for i in range(len(out)):
        if rng.random() < 0.55:
            t0 = int(rng.integers(0, NUM_FRAMES - 6))
            tw = int(rng.integers(2, 7))
            out[i, t0 : t0 + tw, :, :] = 0.0
        if rng.random() < 0.55:
            f0 = int(rng.integers(0, NUM_MEL_BINS - 5))
            fw = int(rng.integers(1, 5))
            out[i, :, f0 : f0 + fw, :] = 0.0
    return out


def format_c_array(name: str, data: bytes) -> str:
    lines = [f"static const unsigned char {name}[] __attribute__((aligned(16))) = {{"]
    for i in range(0, len(data), 16):
        chunk = ", ".join(f"0x{b:02x}" for b in data[i : i + 16])
        lines.append(f"    {chunk},")
    lines.append("};")
    lines.append(f"static const unsigned int {name}_len = {len(data)}U;")
    return "\n".join(lines)


def format_pcm_array(name: str, pcm: np.ndarray) -> str:
    vals = pcm.tolist()
    lines = [f"static const int16_t {name}[{len(vals)}] = {{"]
    for i in range(0, len(vals), 16):
        chunk = ", ".join(str(v) for v in vals[i : i + 16])
        lines.append(f"    {chunk},")
    lines.append("};")
    return "\n".join(lines)


def eval_tflite(tflite_path: Path, x_f32: np.ndarray, y_true: np.ndarray) -> dict:
    interp = tf.lite.Interpreter(model_path=str(tflite_path))
    interp.allocate_tensors()
    in_det = interp.get_input_details()[0]
    out_det = interp.get_output_details()[0]
    in_scale, in_zp = in_det["quantization"]
    out_scale, out_zp = out_det["quantization"]

    preds, probs_wake = [], []
    for i in range(len(x_f32)):
        q_in = quantize_to_int8(x_f32[i : i + 1], in_scale, in_zp)
        interp.set_tensor(in_det["index"], q_in)
        interp.invoke()
        q_out = interp.get_tensor(out_det["index"])[0]
        f_out = (q_out.astype(np.float32) - out_zp) * out_scale
        preds.append(int(np.argmax(f_out)))
        probs_wake.append(float(f_out[2]))

    preds = np.array(preds)
    probs_wake = np.array(probs_wake)
    pos_mask = y_true == 2
    neg_mask = y_true != 2
    tp = int(np.sum((preds == 2) & pos_mask))
    fn = int(np.sum((preds != 2) & pos_mask))
    fp = int(np.sum((preds == 2) & neg_mask))
    return {
        "accuracy": float(np.mean(preds == y_true)),
        "recall": tp / max(1, tp + fn),
        "false_accept_rate": fp / max(1, int(np.sum(neg_mask))),
        "tp": tp,
        "fn": fn,
        "fp": fp,
        "probs_wake": probs_wake,
    }


def export_and_deploy(export_model: tf.keras.Model, x_train: np.ndarray, x_val: np.ndarray, y_val: np.ndarray, ds) -> None:
    def rep_ds():
        for i in range(0, min(len(x_train), 500)):
            yield [x_train[i : i + 1]]

    converter = tf.lite.TFLiteConverter.from_keras_model(export_model)
    converter.optimizations = [tf.lite.Optimize.DEFAULT]
    converter.representative_dataset = rep_ds
    converter.target_spec.supported_ops = [tf.lite.OpsSet.TFLITE_BUILTINS_INT8]
    converter.inference_input_type = tf.int8
    converter.inference_output_type = tf.int8
    tflite_bytes = converter.convert()

    int8_path = OUT_DIR / "hello_duvi_int8.tflite"
    int8_path.write_bytes(tflite_bytes)
    print(f"Exported INT8 TFLite: {int8_path} ({len(tflite_bytes)} bytes / {len(tflite_bytes)/1024:.1f} KB)")

    metrics = eval_tflite(int8_path, x_val, y_val)
    print(
        f"INT8 Held-Out Unseen-Voices Eval -> acc={metrics['accuracy']:.4f}, "
        f"wake_recall={metrics['recall']:.4f} (tp={metrics['tp']}, fn={metrics['fn']}), "
        f"false_accept_rate={metrics['false_accept_rate']:.4f} (fp={metrics['fp']})"
    )

    vela_exe = Path(sys.executable).parent / "vela.exe"
    subprocess.run(
        [
            str(vela_exe),
            str(int8_path),
            "--accelerator-config",
            "ethos-u55-128",
            "--optimise",
            "Size",
            "--output-dir",
            str(OUT_DIR),
        ],
        check=True,
    )
    vela_path = OUT_DIR / "hello_duvi_int8_vela.tflite"
    vela_bytes = vela_path.read_bytes()
    print(f"Vela Ethos-U55-128 compiled: {vela_path} ({len(vela_bytes)} bytes / {len(vela_bytes)/1024:.1f} KB)")

    qemu_pos, qemu_neg = ds["qemu_pos"], ds["qemu_neg"]
    for label, pcm in [("qemu_pos ('hello duvi')", qemu_pos), ("qemu_neg ('hello')", qemu_neg)]:
        f = extract_log_mel(pcm)[None, :, :, None]
        interp = tf.lite.Interpreter(model_path=str(int8_path))
        interp.allocate_tensors()
        in_d, out_d = interp.get_input_details()[0], interp.get_output_details()[0]
        interp.set_tensor(in_d["index"], quantize_to_int8(f, in_d["quantization"][0], in_d["quantization"][1]))
        interp.invoke()
        q_o = interp.get_tensor(out_d["index"])[0]
        probs = (q_o.astype(np.float32) - out_d["quantization"][1]) * out_d["quantization"][0]
        print(f"Sanity {label}: silence={probs[0]:.3f}, other={probs[1]:.3f}, hello_duvi={probs[2]:.3f}")

    model_hdr = "\n".join(
        [
            "/* Auto-generated by eyewear/wake_word/train_model.py (microWakeWord MixedNet + OWW distilled) */",
            "#ifndef DUVI_WAKE_WORD_MODEL_H_",
            "#define DUVI_WAKE_WORD_MODEL_H_",
            "",
            "#ifdef CONFIG_ARM_ETHOS_U",
            format_c_array("g_hello_duvi_model", vela_bytes),
            "#else",
            format_c_array("g_hello_duvi_model", tflite_bytes),
            "#endif",
            "",
            "#endif /* DUVI_WAKE_WORD_MODEL_H_ */",
            "",
        ]
    )
    (HALO_DUVI_SRC / "wake_word_model.h").write_text(model_hdr, encoding="utf-8")

    samples_hdr = "\n".join(
        [
            "/* Auto-generated held-out unseen-voice test clips (16 kHz mono int16 PCM) */",
            "#ifndef DUVI_WAKE_TEST_SAMPLES_H_",
            "#define DUVI_WAKE_TEST_SAMPLES_H_",
            "",
            "#include <stdint.h>",
            "",
            format_pcm_array("g_test_pcm_hello_duvi", qemu_pos),
            "",
            format_pcm_array("g_test_pcm_negative", qemu_neg),
            "",
            "#endif /* DUVI_WAKE_TEST_SAMPLES_H_ */",
            "",
        ]
    )
    (HALO_DUVI_SRC / "wake_test_samples.h").write_text(samples_hdr, encoding="utf-8")
    print(f"Wrote {HALO_DUVI_SRC / 'wake_word_model.h'} and wake_test_samples.h")


def train_pipeline(finetune: bool = False, train_base: bool = False) -> None:
    OUT_DIR.mkdir(parents=True, exist_ok=True)
    if train_base:
        print("=== Stage 1: Building clean multi-voice + real-noise BASE dataset (no user takes) ===")
        generate_dataset.build_dataset(include_user=False)

    ds = np.load(DATASET_PATH)
    print("Extracting log-mel features...")
    x_train = extract_split(ds["x_train"])
    y_train = ds["y_train"]
    x_val = extract_split(ds["x_val"])
    y_val = ds["y_val"]
    print(f"Features ready: x_train={x_train.shape}, x_val={x_val.shape}")

    tf.keras.utils.set_random_seed(42)
    rng = np.random.default_rng(7)

    if finetune:
        if not BASE_CKPT_PATH.exists():
            print(f"Base checkpoint {BASE_CKPT_PATH} not found; training base model first...")
            train_pipeline(finetune=False, train_base=True)
            ds = np.load(DATASET_PATH)
            x_train = extract_split(ds["x_train"])
            y_train = ds["y_train"]
            x_val = extract_split(ds["x_val"])
            y_val = ds["y_val"]

        print(f"=== Fine-tuning from {BASE_CKPT_PATH} at low LR (2e-4, early stopping) ===")
        model = build_microwake_mixednet(include_distill=False)
        base_saved = tf.keras.models.load_model(BASE_CKPT_PATH, compile=False)
        model.set_weights(base_saved.get_weights())
        model.compile(
            optimizer=tf.keras.optimizers.Adam(learning_rate=2.0e-4),
            loss="sparse_categorical_crossentropy",
            metrics=["accuracy"],
        )
        epochs = 12
        best_score, best_weights, no_imp = -1e9, model.get_weights(), 0
        for ep in range(1, epochs + 1):
            perm = rng.permutation(len(x_train))
            xs = spec_augment(x_train[perm], rng)
            ys = y_train[perm]
            hist = model.fit(xs, ys, batch_size=64, epochs=1, validation_data=(x_val, y_val), verbose=0)
            tr_acc, va_acc, va_loss = float(hist.history["accuracy"][0]), float(hist.history["val_accuracy"][0]), float(hist.history["val_loss"][0])
            score = va_acc - 0.15 * va_loss
            print(f"Finetune Epoch {ep:02d}/{epochs} - train_acc={tr_acc:.4f} val_acc={va_acc:.4f} val_loss={va_loss:.4f} (gap={tr_acc-va_acc:+.4f})")
            if score > best_score:
                best_score, best_weights, no_imp = score, model.get_weights(), 0
            else:
                no_imp += 1
                if no_imp >= 4:
                    print(f"Early stopping at epoch {ep} (preventing overfit).")
                    break
    else:
        oww_train = compute_oww_teacher_embeddings(ds["x_train"])
        oww_val = compute_oww_teacher_embeddings(ds["x_val"])
        if oww_train is not None and oww_val is not None:
            print(f"OpenWakeWord teacher distillation active: {oww_train.shape} embeddings")
            train_model = build_microwake_mixednet(include_distill=True)
            train_model.compile(
                optimizer=tf.keras.optimizers.Adam(learning_rate=1.5e-3),
                loss={"probs": "sparse_categorical_crossentropy", "emb_norm": "cosine_similarity"},
                loss_weights={"probs": 1.0, "emb_norm": 0.15},
                metrics={"probs": "accuracy"},
            )
        else:
            train_model = build_microwake_mixednet(include_distill=False)
            train_model.compile(
                optimizer=tf.keras.optimizers.Adam(learning_rate=1.5e-3),
                loss="sparse_categorical_crossentropy",
                metrics=["accuracy"],
            )

        epochs = 32
        best_score, best_weights = -1e9, None
        for ep in range(1, epochs + 1):
            if ep == 16:
                train_model.optimizer.learning_rate.assign(5e-4)
            elif ep == 24:
                train_model.optimizer.learning_rate.assign(1.5e-4)
            perm = rng.permutation(len(x_train))
            xs = spec_augment(x_train[perm], rng)
            ys = y_train[perm]
            if oww_train is not None:
                hist = train_model.fit(
                    xs,
                    {"probs": ys, "emb_norm": oww_train[perm]},
                    batch_size=64,
                    epochs=1,
                    validation_data=(x_val, {"probs": y_val, "emb_norm": oww_val}),
                    verbose=0,
                )
                tr_acc = float(hist.history["probs_accuracy"][0])
                va_acc = float(hist.history["val_probs_accuracy"][0])
                va_loss = float(hist.history["val_probs_loss"][0])
            else:
                hist = train_model.fit(xs, ys, batch_size=64, epochs=1, validation_data=(x_val, y_val), verbose=0)
                tr_acc = float(hist.history["accuracy"][0])
                va_acc = float(hist.history["val_accuracy"][0])
                va_loss = float(hist.history["val_loss"][0])
            score = va_acc - 0.15 * va_loss
            # Extract inference-only weights (identical layers minus optional oww_proj / emb_norm)
            if score > best_score:
                best_score = score
                best_weights = [l.get_weights() for l in train_model.layers if l.name not in ("oww_proj", "emb_norm")]
            if ep % 4 == 0 or ep == epochs:
                print(f"Base Epoch {ep:02d}/{epochs} - train_acc={tr_acc:.4f} val_acc={va_acc:.4f} val_loss={va_loss:.4f} (gap={tr_acc-va_acc:+.4f})")

        base_infer = build_microwake_mixednet(include_distill=False)
        for dst, w in zip(base_infer.layers, best_weights):
            dst.set_weights(w)
        base_infer.save(BASE_CKPT_PATH)
        print(f"Saved clean base checkpoint -> {BASE_CKPT_PATH}")
        best_weights = base_infer.get_weights()

    export_model = build_microwake_mixednet(batch_size=1, include_distill=False)
    export_model.set_weights(best_weights)
    export_and_deploy(export_model, x_train, x_val, y_val, ds)


def main():
    p = argparse.ArgumentParser()
    p.add_argument("--train-base", action="store_true", help="Train clean multi-voice base_model.keras (no user takes)")
    p.add_argument("--finetune", action="store_true", help="Low-LR fine-tune from base_model.keras on dataset_16k.npz")
    args = p.parse_args()
    train_pipeline(finetune=args.finetune, train_base=args.train_base)


if __name__ == "__main__":
    main()
