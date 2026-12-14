"""MockEyewearDevice: laptop mic/camera standing in for Duvi eyewear.

Implements the adapter contract from duvi_eyewear_protocol_v1.md section 13.
Uses the SAME duvi_frames codec as the real Halo BLE adapter.

Audio contract: 16 kHz mono 16-bit LE PCM, 320 samples = 640 bytes = 20 ms.
"""

import queue
import struct
import threading
import zlib

import numpy as np
import sounddevice as sd
import cv2

from duvi_frames import (
    HELLO, EVENT_BUTTON, EVENT_TAP, PHOTO_CHUNK, PHOTO_END,
    encode, decode,
)

SAMPLE_RATE = 16000
BLOCK_SAMPLES = 320          # 20 ms at 16 kHz
FRAME_BYTES = BLOCK_SAMPLES * 2   # 640 bytes


class MockEyewearDevice:
    def __init__(self):
        self.capabilities = 0b00000111  # mic + speaker + camera
        self.seq = 0
        self.packet_loss = 0.0
        self.mic_q = queue.Queue()
        self.audio_q = queue.Queue()
        self.mic_stream = None
        self.out_stream = None
        self.listeners = []
        self.cam = None
        self._stdin_thread = None

    # ---------- connection ----------
    def connect(self, allowlist=None):
        return {
            "eui": "MOCK0001",
            "fw": "mock-1.0",
            "capabilities": self.capabilities,
        }

    def disconnect(self):
        self.stopMic()
        self.playClear()
        if self.cam is not None:
            self.cam.release()
            self.cam = None

    def _next(self):
        self.seq = (self.seq + 1) & 0xFFFF
        return self.seq

    def hello(self):
        payload = struct.pack("<BB8sI", 1, self.capabilities, b"MOCK0001", 0)
        return encode(HELLO, self._next(), payload)

    # ---------- microphone ----------
    def startMic(self, cfg=None):
        if self.mic_stream is not None:
            return

        def cb(indata, frames, time, status):
            # indata is int16 native little-endian on x86/x64
            data = bytes(indata)
            if len(data) == FRAME_BYTES:
                self.mic_q.put(data)

        self.mic_stream = sd.InputStream(
            samplerate=SAMPLE_RATE,
            channels=1,
            dtype="int16",
            blocksize=BLOCK_SAMPLES,
            callback=cb,
        )
        self.mic_stream.start()

    def stopMic(self):
        if self.mic_stream is not None:
            self.mic_stream.stop()
            self.mic_stream.close()
            self.mic_stream = None

    def micFrames(self):
        while True:
            data = self.mic_q.get()
            if data is None:      # sentinel used by tests
                return
            yield data

    # ---------- speaker ----------
    def _ensure_output(self):
        if self.out_stream is not None:
            return

        def cb(outdata, frames, time, status):
            want = frames * 2
            try:
                chunk = self.audio_q.get(timeout=0.2)
            except queue.Empty:
                chunk = b""
            chunk = (chunk + b"\x00" * want)[:want]
            outdata[:] = np.frombuffer(chunk, dtype="<i2").reshape(-1, 1)

        self.out_stream = sd.OutputStream(
            samplerate=SAMPLE_RATE,
            channels=1,
            dtype="int16",
            blocksize=BLOCK_SAMPLES,
            callback=cb,
        )
        self.out_stream.start()

    def playAudio(self, pcm: bytes):
        self._ensure_output()
        for i in range(0, len(pcm), FRAME_BYTES):
            self.audio_q.put(bytes(pcm[i:i + FRAME_BYTES]))

    def playClear(self):
        while not self.audio_q.empty():
            try:
                self.audio_q.get_nowait()
            except queue.Empty:
                break
        if self.out_stream is not None:
            self.out_stream.stop()
            self.out_stream.close()
            self.out_stream = None

    # ---------- camera ----------
    def capturePhoto(self, quality=1):
        if self.cam is None:
            self.cam = cv2.VideoCapture(0)
        ok, frame = self.cam.read()
        if not ok:
            raise RuntimeError("no camera frame")
        frame = cv2.resize(frame, (640, 480))
        target = 60000  # Halo VGA JPEG budget ~40-60 KB
        qualities = [70, 60, 50, 40, 30] if quality == 1 else (
            [50, 40, 30] if quality == 0 else [90, 80, 70]
        )
        blob = None
        for q in qualities:
            ok, jpg = cv2.imencode(".jpg", frame, [cv2.IMWRITE_JPEG_QUALITY, q])
            if not ok:
                raise RuntimeError("JPEG encode failed")
            blob = jpg.tobytes()
            if len(blob) <= target:
                break

        pid = self._next()
        step = 480
        chunks = [blob[i:i + step] for i in range(0, len(blob), step)]
        frames = []
        for i, chunk in enumerate(chunks):
            payload = struct.pack("<IHH", pid, i, len(chunks)) + chunk
            frames.append(encode(PHOTO_CHUNK, self._next(), payload))
        frames.append(encode(PHOTO_END, self._next(),
                             struct.pack("<II", len(blob), zlib.crc32(blob))))
        return frames, blob

    # ---------- events ----------
    def onEvent(self, cb):
        self.listeners.append(cb)

    def inject(self, text):
        table = {
            "tap single": (EVENT_TAP, b"single"),
            "tap double": (EVENT_TAP, b"double"),
            "tap triple": (EVENT_TAP, b"triple"),
            "button single": (EVENT_BUTTON, b"single"),
            "button double": (EVENT_BUTTON, b"double"),
        }
        if text not in table:
            return False
        kind, payload = table[text]
        frame = encode(kind, self._next(), payload)
        for cb in self.listeners:
            cb(decode(frame))
        return True

    def startEventConsole(self):
        """Optional: type 'tap single' etc. in stdin to inject events."""
        if self._stdin_thread is not None:
            return

        def loop():
            while True:
                try:
                    line = input().strip().lower()
                except EOFError:
                    return
                self.inject(line)

        self._stdin_thread = threading.Thread(target=loop, daemon=True)
        self._stdin_thread.start()
