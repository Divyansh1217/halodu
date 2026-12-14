# Duvi Eyewear Protocol v1 — Brilliant Labs Halo (Zephyr)

Status: proposed, 2026-12-11. Scope: the contract implemented by the Halo Lua app and by all four
Duvi host shells (Windows, macOS, Android, iOS). It is intentionally layered on the firmware's
existing Lua service, so v1 needs **no firmware fork**. A firmware fork is only needed if we later
replace the GATT schema or audio pipeline.

Sources: `brilliantlabsAR/halo-firmware` → `applications/halo/PROTOCOL.md`, `BLE_SERVICES.md`,
`SETUP.md`, `FLASHING.md`. Verify any "must confirm" item against the exact firmware build used.

---

## 1. Principles

1. **One contract, four hosts.** The agent never sees platform code; every host implements the
   same commands and events.
2. **The glasses stay thin.** Lua handles framing, events and chunking. STT, agent, TTS and storage
   live on the host.
3. **Version everything.** `protocol_version` is in the first message; mismatches fail cleanly.
4. **Degrade by capability.** A missing feature (e.g. camera) hides its UI; it never crashes a session.
5. **Stock firmware first.** v1 runs on the shipped Halo firmware as `main.lua`. OTA is the update
   mechanism.

---

## 2. BLE transport

### 2.1 Advertising and connection

- Device name: `Halo XX` (XX = 4th byte of EUI-48).
- Advertises the Lua service UUID `7A230001-5475-A6A4-654C-8431F6AD49C4`.
- Scan response: appearance `0x01C0` (eye-glasses), battery `0x180F`, ANCS solicitation (iOS),
  LE Audio announcements as space permits.
- Host scans for the Lua service UUID and connects to the nearest matching device.
- Halo holds **one connection at a time** and stores **up to 5 bonds** (LRU).
- Unknown peers are accepted only during the pairing window (hold button 5 s, ~60 s window) or
  when the device has no bonds yet.

### 2.2 Services and characteristics

| Service | UUID | Characteristic | UUID (short) | Direction | Use |
|---|---|---|---|---|---|
| Lua | `7A230001-5475-A6A4-654C-8431F6AD49C4` | RX | `7A230002` | host → device, Write / Write Without Response | Duvi command frames |
| Lua | same | TX | `7A230003` | device → host, Notify | Duvi event frames + text logs |
| Lua | same | AUDIO RX | `7A230005` | host → device, Write Without Response | Optional direct TTS stream |
| Lua | same | VIDEO | `7A230004` | device → host, Notify | Listed in `BLE_SERVICES.md` — **confirm on target firmware** |
| Lua | same | AUDIO TX | `7A230006` | device → host, Notify | Listed in `BLE_SERVICES.md` — **confirm on target firmware** |
| Battery | `0x180F` | Level | `0x2A19` | Read, Notify | 0–100% |
| Battery | `0x180F` | State | `0x2A1A` | Read, Notify | charging / discharging bits |
| OTA (SMP) | `8D53DC1D-1DB7-4CD3-868B-8A527460AA84` | SMP | `DA2E7828` | Write, Notify | MCUboot DFU |
| LE Audio | `0x1850` | BAP/PACS/TMAP/VCS/MICS | — | ISO | Optional standard audio path |

**v1 uses only the Lua RX/TX data channel.** `AUDIO RX`, `VIDEO`, `AUDIO TX` and LE Audio are
optional fast paths for v2. Keeping to one channel avoids the BLE GATT-user slot limit
(`BLE_GATT_USER_NB = 12`; ANCS + AICS already conflict).

### 2.3 MTU and pacing

- Negotiated MTU is typically 512. `frame.bluetooth.max_length()` returns MTU − 1 (the marker byte).
- `frame.bluetooth.send(data)` prefixes `0x01` and fragments large payloads on the device.
- One host write with the `0x01` marker = **one** receive callback on the device.
- Device receive queue defaults to 4 KB; each queued packet costs `len + 2` bytes. When full the
  ATT write fails with `Insufficient Resources`. Write-with-response can retry; write-without-
  response drops silently.
- At startup Lua must call `frame.bluetooth.receive_buffer_size(16384)` before streaming.
- Host keeps at most `size / (packet + 2)` packets unacknowledged; device sends an ACK every 8
  chunks. Use **write-with-response for commands**, **write-without-response for audio/photo data**.
- Connection interval: request **15 ms** during bulk transfer, **30 ms** at rest. macOS/iOS only
  grant multiples of 15 ms; macOS can refuse requests for several seconds after connect.

---

## 3. Framing

### 3.1 Host → device (Lua RX)

Each write begins with the firmware marker `0x01`, followed by a Duvi frame. The shared codec
`duvi_frames.encode()` produces only the bytes **after** the marker; the host prepends `0x01` and
the host strips it from notifications before calling `decode()`.

```
offset  size  field
0       1     version       = 0x01
1       1     type          (see 4.1)
2       2     seq           uint16 LE
4       2     length        uint16 LE, payload bytes
6       N     payload
6+N     2     crc16         CRC-16/CCITT over bytes [0 .. 6+N)
```

Keep each write ≤ `max_length()` (normally 511 bytes), so payload ≤ 503 bytes.

### 3.2 Device → host (Lua TX)

`frame.bluetooth.send()` adds the same `0x01` marker and the same frame layout. TX also carries
plain REPL text. Rule:

- If the first byte is `0x01` → parse as a Duvi frame.
- Otherwise → treat as a text log line, prefix `LOG ` for the host adapter.

`print()` is used only for debug; all protocol traffic is binary frames via
`frame.bluetooth.send()`.

### 3.3 Sequencing and reliability

- Commands (HELLO, START_MIC, CAPTURE, PLAY_START, PLAY_STOP, ACK, ERROR) use `seq` and require an
  ACK frame with the same `seq`. Retry up to 3 times with 250 ms backoff.
- Streams (MIC_DATA, AUDIO_DATA, PHOTO_CHUNK) are seq-numbered but not retransmitted. The receiver
  detects gaps, drops stale frames and continues.
- `seq` is per-direction, incrementing, wrapping at 65535.

---

## 4. Message types

### 4.1 Type table

| Code | Name | Direction | Reliable | Payload |
|---|---|---|---|---|
| `0x01` | HELLO | both | yes | version, device EUI, firmware tag, capabilities bitmask, nonce |
| `0x02` | HELLO_ACK | both | yes | accepted version, host nonce, host capabilities |
| `0x03` | ACK | both | yes | acked seq |
| `0x04` | ERROR | both | yes | error code, seq, message |
| `0x10` | START_MIC | host → device | yes | format config |
| `0x11` | STOP_MIC | host → device | yes | — |
| `0x12` | MIC_DATA | device → host | no | seq, 640-byte PCM frame |
| `0x20` | PLAY_START | host → device | yes | format config |
| `0x21` | AUDIO_DATA | host → device | no | seq, PCM/LC3 bytes |
| `0x22` | PLAY_STOP | host → device | yes | — |
| `0x23` | PLAY_CLEAR | host → device | yes | — (barge-in) |
| `0x30` | CAPTURE | host → device | yes | quality, photo id |
| `0x31` | PHOTO_CHUNK | device → host | no | photo id, index, count, JPEG bytes |
| `0x32` | PHOTO_END | device → host | yes | photo id, total bytes, crc32 |
| `0x40` | EVENT_BUTTON | device → host | yes | gesture: single / double |
| `0x41` | EVENT_TAP | device → host | yes | gesture: single / double / triple |
| `0x42` | BATTERY | device → host | yes | level 0–100, charging flag |
| `0x50` | PING | both | yes | timestamp |
| `0x51` | PONG | both | yes | timestamp |
| `0x60` | STATE | device → host | yes | current mode: idle / mic / play / capture |

### 4.2 Capabilities bitmask

| Bit | Capability |
|---|---|
| 0 | microphone |
| 1 | speaker |
| 2 | camera |
| 3 | button |
| 4 | imu_tap |
| 5 | battery |
| 6 | hud (present but unused in Duvi v1) |
| 7 | le_audio |

Host hides UI for any capability bit that is 0.

---

## 5. Session state machine

```
DISCONNECTED → CONNECTED → BONDED → HELLO → READY → {MIC | PLAY | CAPTURE} → READY → DISCONNECTED
```

- After a bonded connection, the host sends HELLO within 1 s.
- Device replies HELLO_ACK. If `protocol_version` or capabilities are incompatible, host sends
  ERROR `0x01` (unsupported version) and disconnects cleanly.
- Only one active stream at a time: `MIC`, `PLAY` and `CAPTURE` are mutually exclusive on device.
  A request for a different mode is answered with ERROR `0x09` (busy).
- `PLAY_CLEAR` is always allowed and immediately stops playback — this is barge-in.
- On disconnect, both sides return to `READY` on next connect; no stream state is preserved.

---

## 6. Audio

### 6.1 Downlink — TTS to speaker

Default format, chosen to match Duvi's existing backend unchanged:

| Field | Value |
|---|---|
| encoder | `pcm` |
| sample_rate | 16000 |
| channels | 1 |
| bit_depth | 16 |
| byte order | little-endian |
| frame | 640 bytes = 20 ms |
| volume | 70 (host-adjustable) |

Lua: `frame.speaker.start({encoder="pcm", sample_rate=16000, channels=1, volume=70})`.

`PLAY_START` carries the config. `AUDIO_DATA` carries 640-byte frames (or MTU-sized chunks; the
firmware joins split frames). `PLAY_STOP` calls `frame.speaker.stop()` and discards buffered audio.
`PLAY_CLEAR` stops immediately and flushes — no ghost audio after barge-in.

Optional LC3 profile for v2: 16 kHz, 10 ms, 40-byte frame (or 7.5 ms / 30 bytes), bitrate 16000,
matching the LE Audio source/sink tables in `BLE_SERVICES.md`.

### 6.2 Uplink — microphones to Duvi

| Field | Value |
|---|---|
| encoder | PCM |
| sample_rate | 16000 |
| channels | 1 |
| bit_depth | 16 |
| frame | 640 bytes = 20 ms |
| chunking | device reads mic and sends 640-byte MIC_DATA frames |

The host reassembles to exactly the `pcm_16000` contract already used by Duvi. If the mic API
returns a different chunk size, the Lua app buffers to 640 bytes before sending. **Confirm the
exact `frame.microphone.read()` chunk size on the target firmware.**

Arbitration: LE Audio preempts the custom Lua mic channel. Hosts must not open an LE Audio stream
and START_MIC at the same time; `frame.microphone.status()` reports `"le_audio"` when preempted.

---

## 7. Photo capture

- `CAPTURE` payload: `quality` (0 = normal, 1 = high, 2 = very_high) + `photo_id` (uint32).
- `frame.camera.capture()` writes JPEG into the dedicated 128 KB buffer; a VERY_HIGH capture is
  about 80–85 KB. The image can be streamed without touching `/lfs`.
- `PHOTO_CHUNK` payload:

```
photo_id   uint32 LE
index      uint16 LE
count      uint16 LE
bytes      N (≤ 495 after the 8-byte header)
```

- Chunk size = `frame.bluetooth.max_length()` minus our 8-byte header and 6-byte frame envelope.
- `PHOTO_END` carries the total byte count and CRC-32 so the host can verify reassembly.
- On error, device sends ERROR `0x07` (capture failed) and releases the camera.
- Do **not** build the whole JPEG as a Lua string: the largest built string is ~267 KB (~242 KB
  while the mic runs). Stream from the capture buffer instead.
- Over BLE this is a snapshot, not live video. One photo takes roughly 1–2 s at 15 ms interval.

---

## 8. Controls

| Input | Duvi action |
|---|---|
| IMU single tap | Push-to-talk (START_MIC / STOP_MIC) |
| IMU double tap | Capture photo |
| IMU triple tap | Mute / cancel current reply |
| Button single | Accept / confirm |
| Button double | Dismiss / repeat |

Do **not** map long press: firmware reserves 2 s (sleep), 5 s (pairing window) and 15 s (ship mode
with factory reset). Use `frame.imu.tap_callback()` for single/double/triple; note a single tap is
reported one gesture window late, because the detector waits for a possible double/triple.

Default tap config: `threshold = 200`, axis `z`, mode `normal`. Hosts may expose these as settings.
Callbacks that wrap `frame.standby()` / `frame.sleep()` in `pcall` must re-raise the `"interrupted"`
error, or `0x03` cannot reach the REPL.

---

## 9. Battery and status

- Subscribe to Battery `0x2A19` notifications; also request `BATTERY` frames on HELLO.
- Duvi UI: warn below 20%, drop to voice-only below 10%, show charging state from `0x2A1A`.
- `STATE` frames are sent on every mode change so the UI can show Listening / Thinking / Speaking.

---

## 10. Power and sleep

| Mode | BLE | Lua | Duvi behavior |
|---|---|---|---|
| standby | connected | suspended, resumes in place | stream pauses and resumes |
| light sleep | connection maintained | VM restarts, `main.lua` runs from top | host must re-send HELLO |
| deep sleep | dropped | VM gone | reconnect and re-handshake |

At the top of `main.lua`, read `frame.wakeup_source()` and send HELLO; do not assume a live session.

---

## 11. Errors

| Code | Meaning |
|---|---|
| `0x01` | unsupported protocol version |
| `0x02` | bad CRC |
| `0x03` | frame too large |
| `0x04` | unknown message type |
| `0x05` | capability not available |
| `0x06` | not ready / no session |
| `0x07` | capture failed |
| `0x08` | audio start failed |
| `0x09` | busy — another stream active |
| `0x0A` | timeout waiting for ACK |

---

## 12. Security

- Firmware images are signed with the **standard MCUboot development key**. That key is public and
  deliberately allows owner-built firmware; it is **not** an anti-tamper control.
- BLE pairing/bonding is the real access control. Require a bonded link before HELLO.
- v1 adds an app-level handshake: nonce in HELLO/HELLO_ACK, device EUI in HELLO. Host keeps an
  allowlist of EUIs it has explicitly paired.
- v1 does **not** add application-layer encryption beyond the BLE link. A firmware fork can add
  HMAC later; do not claim more security than exists.
- `0x05` (remove `main.lua`) and `0x07` (remove all files, keep settings) are dangerous control
  codes — never expose them in the Duvi UI.

---

## 13. Host adapter contract

Every platform shell implements this, using its native BLE API:

```ts
interface EyewearDevice {
  connect(allowlist: string[]): Promise<DeviceInfo>;   // bond + HELLO handshake
  disconnect(): Promise<void>;
  startMic(cfg: AudioConfig): Promise<void>;
  stopMic(): Promise<void>;
  playAudio(pcm: Uint8Array): Promise<void>;
  playClear(): Promise<void>;                          // barge-in
  capturePhoto(quality: 0|1|2): Promise<Uint8Array>;
  onEvent(cb: (e: ButtonEvent|TapEvent|BatteryEvent|StateEvent) => void): void;
  readonly capabilities: number;
}
```

Platform mapping:

| Platform | BLE implementation |
|---|---|
| Windows / macOS | Tauri shell + Python sidecar (`bleak` / Brilliant Python SDK) |
| Android | Flutter + Brilliant Flutter SDK |
| iOS | Flutter + Brilliant Flutter SDK, native CoreBluetooth fallback if needed |
| Web (optional) | Chromium Web Bluetooth only |

---

## 14. Lua app skeleton

```lua
local device = {
  version = 1,
  seq = 0,
  mode = "idle",
  photo = nil
}

frame.bluetooth.receive_buffer_size(16384)

local function reply(kind, acked_seq, payload)
  local frame = string.char(1, kind) ..
                string.char(acked_seq & 0xff, (acked_seq >> 8) & 0xff) ..
                string.char(#payload & 0xff, (#payload >> 8) & 0xff) ..
                payload
  frame.bluetooth.send(frame)
end

frame.bluetooth.receive_callback(function(data)
  if #data < 8 then return end
  local ver, kind = string.byte(data, 1), string.byte(data, 2)
  if ver ~= 1 then return end
  local seq = string.byte(data, 3) + string.byte(data, 4) * 256
  local len = string.byte(data, 5) + string.byte(data, 6) * 256
  local payload = data:sub(7, 6 + len)
  -- dispatch on kind, always reply(kind=0x03, seq) for reliable commands
end)

frame.button.single(function() reply(0x40, 0, "single") end)
frame.button.double(function() reply(0x40, 0, "double") end)

frame.imu.tap_callback(function(kind) reply(0x41, 0, kind) end)

while true do
  local ok, err = pcall(frame.standby, 15)
  if not ok and type(err) == "string" and err:find("interrupted$") then
    error(err, 0)  -- hand the break to the REPL
  end
end
```

The canonical implementation is `eyewear/mock/main.lua`. It appends CRC-16, verifies inbound CRC,
and handles HELLO, START_MIC, PLAY, CAPTURE and control codes. The snippet above is only a shape
reference.

---

## 15. Test checklist

1. Pair from a clean host; confirm bond survives an OTA update.
2. HELLO version mismatch → clean disconnect, no crash.
3. START_MIC → 200×640-byte frames, no gaps on Windows/macOS/Android/iOS.
4. PLAY_START → TTS audio, PLAY_CLEAR stops within one frame.
5. CAPTURE VERY_HIGH → PHOTO_CHUNK + PHOTO_END, CRC-32 matches.
6. Tap single/double/triple → correct events, no double-reporting.
7. Battery notification below 20% → Duvi UI warning.
8. Standby/light sleep → HELLO re-handshake on wake.
9. Bulk photo transfer at 15 ms interval, return to 30 ms afterwards.
10. Bad CRC and seq gaps → no crash, clean ERROR.

---

## 16. Open questions

- Are `VIDEO` (`...0004`) and `AUDIO TX` (`...0006`) present on the exact firmware we ship?
  `PROTOCOL.md` omits them while `BLE_SERVICES.md` lists them.
- Exact `frame.microphone.read()` chunk size and latency at 16 kHz.
- Whether to use AUDIO RX for TTS in v2 or keep everything on the Lua channel.
- HMAC / device identity beyond BLE bonding (needs firmware fork).
- Whether ANCS solicitation should be disabled to free scan-response space for LE Audio
  announcements (iOS notification access is the trade-off).

---

## 17. Licensing constraints (from `halo-firmware/License.txt`)

`halo-firmware/License.txt` is the **Alif Semiconductor Software License Agreement (Rev. 10/2022)**.
It governs the Alif SDK portions of the repository. Brilliant Labs code is Apache-2.0 and vendored
third-party code (Lua 5.4 MIT, Dogica font OFL-1.1, Adafruit GFX BSD-3, Bosch BMA5xx BSD-3, Arm
Ethos-U Apache-2.0) keeps its own headers. **The per-file header governs; the repository is not
uniformly Apache-2.0.**

Terms that affect Duvi:

| Term | Consequence for us |
|---|---|
| Use and redistribution allowed in source and binary form, with or without modification | We can build and ship modified Halo firmware images |
| Source redistributions must retain Alif copyright notices, conditions and disclaimers | Keep headers intact in any fork; do not strip them |
| Binary redistributions must reproduce notices, **except** images embedded into an Alif-made device or a software update for such a device | OTA images for Halo qualify; still include notices in release notes and distribution materials |
| No endorsement using the Alif name without written permission | Marketing copy must not imply Alif endorsement |
| Software (including modifications and derivative works) **may only be used and executed on Alif microcontrollers, ICs and SoCs** | Alif SDK code cannot be ported to a non-Alif SoC. This kills a "same firmware on a custom non-Alif reference build" plan; that hardware needs a different software stack |
| No copyleft relicensing (GPL, LGPL, AGPL, MPL, CDDL, EPL, CC share-alike listed) | Do not place the Alif code under copyleft. Keep Duvi's own code separate and choose its license deliberately |
| Export-control laws apply | Relevant if we distribute firmware internationally |
| No implied patent or other IP rights; all unexpressed rights reserved | Do not assume patent grants from the source license |
| Auto-termination on breach; AS-IS, no warranties | Compliance failures terminate the license; no warranty recourse |
| Feedback we give Alif may be used by Alif without obligation | Treat support questions as potentially public-domain feedback |
| California law, Northern District of California venue; UN CISG excluded | Legal disputes follow that forum |

**Practical decision:** keep Duvi's Lua app, host adapters and agent code clearly separate from the
Alif SDK tree, preserve all notices, ship OTA images with a notices file, and never combine the
Alif-licensed files with copyleft code. If we ever build our own eyewear hardware, it must either
use Alif silicon or use a completely independent software stack.
