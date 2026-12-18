# Duvi Eyewear Tests

Hardware-in-the-loop test scripts for `halo-firmware/applications/duvi`, modeled after `halo-app-reference/tests` and speaking the Duvi binary protocol (`duvi_proto.c`) over BLE (`7A230001-5475-A6A4-654C-8431F6AD49C4`) or QEMU TCP (`127.0.0.1:7230`).

## Quick Start

### Against real Halo eyewear (BLE)
```powershell
python run_tests.py --name "Halo AB"
python run_tests.py --name "Halo AB" --interactive
python test_microphone.py --name "Halo AB" --seconds 2 --wav mic.wav
python test_events.py --name "Halo AB" --duration 30
```
*(Or omit `--name` to connect to the nearest Halo/Duvi BLE device; `uv run` automatically installs `bleak`.)*

### Against QEMU simulator
```powershell
python run_tests.py --qemu -v
```

## Included Tests

| Script | Tag | Covers |
|---|---|---|
| `test_hello_ping.py` | `auto` | `HELLO` / `HELLO_ACK`, `BATTERY`, `PING` / `PONG` RTT |
| `test_battery.py` | `auto` | `BATTERY` level (0-100%) |
| `test_microphone.py` | `auto` | `START_MIC` -> `MIC_DATA` stream -> `STOP_MIC` + RMS/peak check |
| `test_speaker.py` | `auto` | `PLAY_START` -> 440 Hz `AUDIO_DATA` -> `PLAY_STOP` -> `PLAY_CLEAR` |
| `test_camera.py` | `auto` | `CAPTURE` -> `PHOTO_CHUNK` -> `PHOTO_END` |
| `test_events.py` | `interactive` | `EVENT_BUTTON`, `EVENT_TAP`, and `wake:hello_duvi` |
