#!/usr/bin/env python3
"""Run hardware-in-the-loop tests for Duvi eyewear (BLE or QEMU)."""

import argparse
import shutil
import subprocess
import sys
import time
from pathlib import Path

TESTS_DIR = Path(__file__).resolve().parent

TESTS: list[tuple[str, set[str], str]] = [
    ("test_hello_ping.py", {"auto"}, "HELLO/HELLO_ACK, BATTERY, and PING/PONG"),
    ("test_battery.py", {"auto"}, "Battery percentage reporting"),
    ("test_microphone.py", {"auto"}, "START_MIC -> MIC_DATA -> STOP_MIC"),
    ("test_speaker.py", {"auto"}, "PLAY_START -> AUDIO_DATA -> PLAY_STOP -> PLAY_CLEAR"),
    ("test_camera.py", {"auto"}, "CAPTURE -> PHOTO_CHUNK -> PHOTO_END"),
    ("test_events.py", {"interactive"}, "Button, tap, and 'hello duvi' wake events"),
]

FAIL_MARKERS = ("FAILED:", "Traceback", "AssertionError", "No BLE eyewear found")


def build_cmd(script: Path, args) -> list[str]:
    if shutil.which("uv") and not args.qemu:
        cmd = ["uv", "run", str(script)]
    else:
        cmd = [sys.executable, str(script)]
    if args.qemu:
        cmd.extend(["--qemu", "--host", args.host, "--port", str(args.port)])
    elif args.name:
        cmd.extend(["--name", args.name])
    return cmd


def main() -> int:
    parser = argparse.ArgumentParser(description="Run Duvi eyewear tests over BLE or QEMU.")
    parser.add_argument("--name", default=None, help='BLE device name, e.g. "Halo AB"')
    parser.add_argument("--qemu", action="store_true", help="Run against QEMU TCP bridge")
    parser.add_argument("--host", default="127.0.0.1", help="QEMU host")
    parser.add_argument("--port", type=int, default=7230, help="QEMU port")
    parser.add_argument("--list", action="store_true", help="List available tests")
    parser.add_argument("--only", action="append", default=[], help="Run only named test(s)")
    parser.add_argument("--skip", action="append", default=[], help="Skip named test(s)")
    parser.add_argument("--interactive", action="store_true", help="Include interactive tests")
    parser.add_argument("-v", "--verbose", action="store_true", help="Show full test output")
    args = parser.parse_args()

    if args.list:
        for name, tags, desc in TESTS:
            print(f"{name:22s} [{','.join(sorted(tags)):11s}] {desc}")
        return 0

    selected = []
    for name, tags, desc in TESTS:
        if args.only and name not in args.only:
            continue
        if name in args.skip:
            continue
        if not args.only and "interactive" in tags and not args.interactive:
            continue
        selected.append((name, tags, desc))

    if not selected:
        print("No tests selected.")
        return 1

    passed = 0
    failed = 0
    for name, _tags, _desc in selected:
        script = TESTS_DIR / name
        cmd = build_cmd(script, args)
        t0 = time.perf_counter()
        proc = subprocess.run(cmd, capture_output=True, text=True)
        dt = time.perf_counter() - t0
        out = (proc.stdout or "") + (proc.stderr or "")
        bad = proc.returncode != 0 or any(m in out for m in FAIL_MARKERS)
        if bad:
            failed += 1
            print(f"FAIL  {name} ({dt:.1f}s)")
            print(out.strip())
        else:
            passed += 1
            print(f"PASS  {name} ({dt:.1f}s)")
            if args.verbose and out.strip():
                for line in out.strip().splitlines():
                    print(f"  {line}")

    print(f"\nSummary: {passed} passed, {failed} failed")
    return 0 if failed == 0 else 1


if __name__ == "__main__":
    raise SystemExit(main())
