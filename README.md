# Halo firmware

Firmware for **Halo**, Brilliant Labs' AI glasses — a Zephyr RTOS
application for the Alif Balletto B1 (Cortex-M55 + BLE 5.3 + Ethos-U55
NPU), with a Lua runtime for on-device apps, LE-Audio-style voice
pipelines with on-device echo cancellation, a MIPI-DSI display, and
wireless (BLE OTA) firmware updates.

**Halo owners can build modified firmware and flash it to their own device
over the air.** No cable, no dev kit, no vendor tooling — the device's OTA
update path plus MCUboot's test-boot/auto-revert safety net make
self-built firmware a supported workflow.

## Quick start

**Just want the latest firmware?** Download the signed image from
[Releases](../../releases) and follow
[`applications/halo/FLASHING.md`](applications/halo/FLASHING.md).

**Want to build it yourself?** The last step below needs a working Zephyr
toolchain — Python 3.10+, CMake, Ninja, and the Zephyr SDK —
**[`applications/halo/SETUP.md`](applications/halo/SETUP.md)** walks through
installing each (about ten minutes). This is a west workspace: you don't
clone this repo directly; `west init` assembles a workspace around it.

```bash
pip install west          # in a venv — see the setup guide
mkdir halo-firmware && cd halo-firmware
west init -m https://github.com/brilliantlabsAR/halo-firmware
west update
west build --sysbuild -b halo alif/applications/halo -p
```

The signed OTA image lands at `build/halo/zephyr/zephyr.signed.bin`. Full
environment setup (toolchain, per-OS prerequisites) and the explanation of
the workspace layout: **[`applications/halo/SETUP.md`](applications/halo/SETUP.md)**.
Flashing: **[`applications/halo/FLASHING.md`](applications/halo/FLASHING.md)**.

**Rather not install a toolchain?** You can build inside the CI container
image instead — the recipe is in
[`SETUP.md`](applications/halo/SETUP.md#building-in-the-ci-container-no-local-toolchain).

## Repository tour

| Path | What it is |
|------|-----------|
| `applications/halo/` | The Halo application (boot, BLE, Lua runtime, audio, display) |
| `applications/duvi/` | Custom pure-C Duvi Eyewear OS (`wake_word.cc`, `duvi_proto.c`) + Zephyr QEMU hardware emulators (`hal_sim.c`, `halo_hw_emul.c`, `hal_halo.c`) |
| `mock/` | Duvi host protocol codec (`duvi_frames.py`), Windows-to-QEMU bridge (`test_zephyr_docker_bridge.py`), `halo_smoke.py`, and laptop/Lua mocks |
| `wake_word/` | Offline `"hello duvi"` wake-word trainer (`train_model.py`), 2–4 sample voice calibration (`enroll_voice.py`), and live mic QEMU simulator (`test_wake_sim.py`) |
| `modules/halo/` | Reusable Halo C modules + Lua bindings (AEC, codecs, sensors, BLE services) |
| `modules/lua/`, `modules/canvas/` | Lua 5.4 and the display/canvas + font stack |
| `boards/arm/halo/` | The `halo` Zephyr board definition |
| `drivers/`, `subsys/` | Device drivers and subsystems (Halo-specific + inherited Alif SDK) |
| `samples/halo/` | Small single-peripheral samples (mic, display, sensors, …) |
| `west.yml` | The west manifest pinning Zephyr, HALs, and MCUboot |
| `applications/halo/PROTOCOL.md` | BLE protocol reference for host apps |

Key docs: [`SETUP.md`](applications/halo/SETUP.md) ·
[`FLASHING.md`](applications/halo/FLASHING.md) ·
[`PROTOCOL.md`](applications/halo/PROTOCOL.md) ·
[`BLE_SERVICES.md`](applications/halo/BLE_SERVICES.md) ·
[`LUA_RUNTIME.md`](applications/halo/LUA_RUNTIME.md) ·
[`BUTTON_LED_GUIDE.md`](applications/halo/BUTTON_LED_GUIDE.md) ·
[`PAIRING.md`](PAIRING.md) ·
[`PM_SLEEP.md`](applications/halo/PM_SLEEP.md)

## Duvi Eyewear OS (`applications/duvi/`) — QEMU Simulation & Build Guide

[`applications/duvi/`](applications/duvi/) is a custom pure-C Zephyr 3.6.0 OS implementation of the [**Duvi Eyewear Protocol v1**](applications/duvi/PROTOCOL.md), decoupled behind a hardware abstraction boundary ([`duvi_hal.h`](applications/duvi/src/duvi_hal.h)) so it runs both on physical Halo silicon (`hal_halo.c`) and virtually inside Docker QEMU Cortex-M55 (`hal_sim.c` + [`halo_hw_emul.c`](applications/duvi/src/halo_hw_emul.c)).

### Prerequisites
* **Docker Desktop** (pulls `ghcr.io/brilliantlabsar/halo-firmware-ci:latest` with Zephyr 3.6.0, `west`, Zephyr SDK `0.16.8`, and `qemu-system-arm`)
* **Python 3.10+** for running the host bridge & mock tools in [`mock/`](mock/) (standard library works out of the box for `test_zephyr_docker_bridge.py` and `test_duvi_mock.py`; install `lupa` for `test_halo_emulator.py` and `numpy sounddevice opencv-python-headless` for live laptop mic/camera with `MockEyewearDevice`).

### 1. Build Virtual Cortex-M55 Image (`mps3_an547`)

Compile inside the Linux container (`/tmp/build_sim`) so Zephyr symlinks work cleanly on Windows mounts (`CMAKE_BUILD_PARALLEL_LEVEL=4` avoids OOM when compiling TFLite Micro C++ sources), then copy `zephyr.elf` back to `build_sim/zephyr.elf`:

```powershell
docker run --rm -e CMAKE_BUILD_PARALLEL_LEVEL=4 -v "${PWD}:/work" `
  ghcr.io/brilliantlabsar/halo-firmware-ci:latest `
  bash -c "cd /opt/workspace && west build -b mps3_an547 /work/applications/duvi -d /tmp/build_sim -p && mkdir -p /work/build_sim && cp /tmp/build_sim/zephyr/zephyr.elf /work/build_sim/zephyr.elf"
```

### 2. Boot Halo Zephyr OS + Hardware Emulators in Docker QEMU

Run QEMU (`cortex-m55` / `mps3-an547`) exposing UART1 as the virtual BLE GATT TCP bridge on port `7230`:

```powershell
docker run --rm -it -p 7230:7230 `
  -v "${PWD}:/work" `
  ghcr.io/brilliantlabsar/halo-firmware-ci:latest `
  /opt/toolchains/zephyr-sdk-0.16.8/sysroots/x86_64-pokysdk-linux/usr/bin/qemu-system-arm `
  -cpu cortex-m55 -machine mps3-an547 -nographic -monitor none `
  -icount shift=7,align=off,sleep=off -rtc clock=vm `
  -serial stdio -serial tcp::7230,server,nowait -kernel /work/build_sim/zephyr.elf
```

On boot, QEMU executes self-tests for all emulated hardware blocks (`sim-flash` + LittleFS `/lfs`, `adc_emul`, `gpio_emul` + `input_gpio_button`, `i2c_emul` with real `BMA580` / `QMC6308` / `PAG7982` / `TPS65132` drivers, `dummy_dc` 256×256 display, `speaker_protect` DSP, and TFLite Micro `"hello duvi"` wake-word inference) and prints `ALL DUVI OS VIRTUAL TESTS PASSED` before listening on port `7230`.

> Physical-silicon-only blocks not simulated in QEMU: Alif BLE RF/HCI radio, `T5838` PDM mic capture, `lpcam` pixel DMA, `cdc200`/`mipi_dsi` scanout, Ethos-U55 NPU (QEMU runs the CPU INT8 TFLite model while real Halo hardware builds select the Vela Ethos-U55 NPU model automatically via `CONFIG_ARM_ETHOS_U`), and Alif Secure Enclave.

### 3. Connect from Host to Docker QEMU

While Step 2 is running, open a second terminal in this repository's [`mock/`](mock/) folder:

```powershell
cd mock
python test_zephyr_docker_bridge.py
```

This connects over `127.0.0.1:7230` to the live Zephyr RTOS in Docker and runs protocol handshake (`HELLO` → `HELLO_ACK` + `BATTERY`), `START_MIC`, `PING`/`PONG`, CRC error checks, button/tap events, and unmodified `halo_smoke.py`.

### 4. Offline Mock & Laptop Media Tests (`mock/`)

```powershell
cd mock
python test_duvi_mock.py       # Offline frame codec + MockEyewearDevice logic checks (stdlib only)
pip install lupa
python test_halo_emulator.py   # Runs stock-style main.lua + halo_smoke.py in-process via Lupa
```

### 5. Build Real Halo OTA Binary (`-b halo --sysbuild`)

```powershell
docker run --rm -e CMAKE_BUILD_PARALLEL_LEVEL=4 -v "${PWD}:/work" `
  ghcr.io/brilliantlabsar/halo-firmware-ci:latest `
  bash -c "cd /opt/workspace && west build --sysbuild -b halo /work/applications/duvi -d /tmp/build_halo -p && cp /tmp/build_halo/duvi/zephyr/zephyr.signed.bin /work/duvi.signed.bin"
```

### 6. Offline `"Hello Duvi"` Wake Word (`wake_word/`)

[`applications/duvi/src/wake_word.cc`](applications/duvi/src/wake_word.cc) runs an always-on offline `"hello duvi"` keyword detector on-device with zero cloud calls during idle listening:

* **Architecture (`hello_duvi_mixednet`, [`wake_word/train_model.py`](wake_word/train_model.py)):** `16,755`-param `microWakeWord`-inspired temporal MixedNet on `49×32` CMSIS-DSP log-mel features (`16 kHz`, `1.0 s` sliding window, `200 ms` stride), distilled from `openWakeWord` 96-dim speech embeddings, with a DSP AC-RMS/peak silence gate and `1.5 s` refractory cooldown (`0.78` threshold).
* **Footprint:** **`28.1 KB` Vela (`100%` Ethos-U55 NPU ops, `9.78 KiB` SRAM)** / **`34.8 KB` INT8 TFLite (CPU/QEMU)** compiled directly into [`wake_word_model.h`](applications/duvi/src/wake_word_model.h).
* **Turn Lifecycle:** `DUVI_MODE_IDLE` (local wake listening, `$0` API cost) → `"Hello Duvi"` emits `EVENT_TAP("wake:hello_duvi")` → host sends `START_MIC` (`0x10`, `DUVI_MODE_MIC`) → after STT end-of-utterance / silence timeout, host sends `STOP_MIC` (`0x11`) to return to `DUVI_MODE_IDLE` while BLE stays connected.

```powershell
cd wake_word
python -m venv .venv
.\.venv\Scripts\pip.exe install -r requirements.txt

# 1. Automated QEMU streaming test (silence + 'hello' + unseen 'hello duvi')
.\.venv\Scripts\python.exe test_wake_sim.py

# 2. Live laptop microphone streaming into QEMU Cortex-M55
.\.venv\Scripts\python.exe test_wake_sim.py --mic

# 3. Optional: Record 2–4 takes of your voice, low-LR fine-tune, and rebuild firmware
.\.venv\Scripts\python.exe enroll_voice.py
```

## A note on update safety

OTA uploads default to a **one-shot test boot**: if your image fails to
boot, the device automatically reverts to the previous firmware on the
next reboot. Images are signed with the standard MCUboot development key —
deliberately, so owners can build and flash their own firmware; signing is
not an anti-tamper control on this device, and access control lives in the
BLE pairing layer ([`PAIRING.md`](PAIRING.md)).

## Licensing

This repository is a fork of Alif Semiconductor's Zephyr SDK with the Halo
application added, and it deliberately carries **more than one license**:

- **Brilliant Labs code** (`applications/halo/`, `modules/halo/`, the
  `halo` board, most Halo drivers) — Apache-2.0, per file headers.
- **Alif Semiconductor SDK code** (`samples/`, `subsys/`, most remaining
  `drivers/`, build scaffolding) — the
  [Alif Semiconductor Software License Agreement](License.txt), which
  permits source redistribution but restricts use to Alif silicon and
  forbids relicensing under copyleft terms.
- **Vendored third-party code** — Lua 5.4 (MIT), the Dogica pixel font by
  Roberto Mocci (SIL OFL-1.1, rasterized into the display font headers), the
  Adafruit GFX font structures (BSD-3-Clause), Bosch Sensortec BMA5xx driver
  (BSD-3-Clause), Arm Ethos-U/model code (Apache-2.0), each under its own
  header.

The per-file header governs. The repository as a whole is therefore *not*
uniformly Apache-2.0, and cannot be relicensed as such.

## Contributing

CI builds every PR inside a prebaked container image (see
[`.github/CI.md`](.github/CI.md)). Firmware releases are cut with the
`build-and-release` workflow. Note that a debug/release build rewrites
`applications/halo/VERSION`'s `EXTRAVERSION` line as a side effect — don't
include that hunk in commits.
