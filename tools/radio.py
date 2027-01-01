#!/usr/bin/env python3
"""Record and decode the Megatherm floor heating thermostats (868.3 MHz).

  radio.py check                    test the USB stick
  radio.py record NAME [-t SEC]     record raw radio, then analyse it
  radio.py analyse FILE.cu8         analyse a recording again

This tool only receives. It never transmits.
"""
import argparse
import dataclasses
import datetime
import json
import os
import pathlib
import re
import shutil
import subprocess
import sys

import numpy as np

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent.parent / "megatherm"))
import decoder
from decoder import RATE
from listen import FREQ, GAIN

HERE = pathlib.Path(__file__).resolve().parent
CAPTURES = HERE / "captures"


def tool(name):
    override = os.environ.get("MEGATHERM_" + name.upper())
    local = pathlib.Path.home() / ".local/bin" / name
    found = override or (str(local) if local.exists() else shutil.which(name))
    if not found:
        sys.exit(f"{name} is not installed")
    return found


def readings(path):
    """Decode a whole recording, 10 seconds at a time to save memory."""
    raw = np.memmap(path, dtype=np.uint8, mode="r")
    step = 10 * RATE
    overlap = 20 * RATE // 1000  # more than one message, so none is lost at a joint
    out = []
    for start in range(0, len(raw) // 2, step):
        part = decoder.from_cu8(raw[2 * start:2 * (start + step + overlap)])
        for r in decoder.decode(part):
            at_s = round(start / RATE + r.at_s, 4)
            if not out or at_s - out[-1].at_s > 0.003:  # not already found in the overlap
                out.append(dataclasses.replace(r, at_s=at_s))
    return out


def check_rate(path):
    m = re.search(r"_(\d+)k\.cu8$", path.name)
    if not m:
        sys.exit("File name must end in _<rate>k.cu8, such as x_868.25M_1000k.cu8")
    if int(m.group(1)) * 1000 != RATE:
        sys.exit(f"Only recordings with {RATE // 1000}k samples per second can be decoded")


def bursts(path):
    """Find transmissions by energy alone, whether or not a decoder knows them.

    Returns (list of bursts, highest percentage of clipped samples in any burst).
    """
    check_rate(path)
    block = RATE // 1000  # 1 ms
    raw = np.memmap(path, dtype=np.uint8, mode="r")
    n = len(raw) // (2 * block)
    if n < 10:
        sys.exit(f"{path} is too short to analyse")
    power = np.empty(n)
    clipped = np.empty(n)
    for start in range(0, n, 1000):
        stop = min(start + 1000, n)
        part = np.asarray(raw[start * 2 * block:stop * 2 * block])
        clipped[start:stop] = ((part == 0) | (part == 255)).reshape(stop - start, -1).mean(axis=1)
        x = (part.astype(np.float32) - 127.5).reshape(stop - start, block, 2)
        x -= x.mean(axis=1, keepdims=True)
        power[start:stop] = (x ** 2).sum(axis=2).mean(axis=1)
    noise = max(float(np.percentile(power, 20)), 0.05)
    found = []
    for i in np.flatnonzero(power > noise * 5):
        if found and i - found[-1][1] <= 15:
            found[-1][1] = int(i)
        else:
            found.append([int(i), int(i)])
    out = []
    worst = 0.0
    for a, b in found:
        if b - a + 1 < 3:
            continue
        worst = max(worst, 100 * float(clipped[a:b + 1].mean()))
        # Frequency: average spectrum of up to 200 ms of the burst.
        seg = np.asarray(raw[a * 2 * block:min(b + 1, a + 200) * 2 * block])
        z = (seg[0::2].astype(np.float32) - 127.5) + 1j * (seg[1::2].astype(np.float32) - 127.5)
        size = 1024
        z = z[:len(z) // size * size].reshape(-1, size)
        spec = (np.abs(np.fft.fft(z * np.hanning(size), axis=1)) ** 2).mean(axis=0)
        spec[[0, 1, -1]] = 0  # receiver's own centre spike
        khz = float(np.fft.fftfreq(size, 1 / RATE)[int(spec.argmax())]) / 1000
        out.append({"at_s": round(a / 1000, 3), "ms": b - a + 1, "offset_khz": round(khz, 1),
                    "db": round(10 * float(np.log10(power[a:b + 1].max() / noise)), 1)})
    return out, worst


def analyse(path):
    path = pathlib.Path(path)
    found, clip = bursts(path)
    msgs = readings(path)
    print(f"\n{path.name}\n  Transmissions seen: {len(found)}")
    for b in found[:40]:
        print(f"    {b['at_s']:8.3f} s  {b['ms']:5d} ms  {b['offset_khz']:+7.1f} kHz  {b['db']:5.1f} dB")
    if len(found) > 40:
        print(f"    ... and {len(found) - 40} more")
    print(f"  Valid messages: {len(msgs)} from {len({m.unit_id for m in msgs})} room units")
    for m in msgs:
        print(f"    {m.at_s:8.3f} s  {m.unit_id}  {m.temperature_c:.1f} C  set to {m.setpoint_c:.1f}  {m.raw}")
    if clip > 5:
        print(f"  WARNING: signal too strong ({clip:.0f}% clipped). Move further away or use a lower -g.")
    if found and not msgs:
        print("  Something transmitted, but not a valid room unit message. Keep this file: it can be examined by hand.")
    if not found:
        print("  Nothing heard. Move closer, or record longer.")
    return found, msgs, clip


def record(args):
    if not re.fullmatch(r"[\w-]+", args.name):
        sys.exit("NAME may only contain letters, digits, - and _")
    CAPTURES.mkdir(exist_ok=True)
    need = args.seconds * RATE * 2
    if shutil.disk_usage(CAPTURES).free < need + 2_000_000_000:
        sys.exit("Not enough free disk space")
    now = datetime.datetime.now()
    path = CAPTURES / f"{now:%Y%m%d-%H%M%S}_{args.name}_868.25M_1000k.cu8"
    print(f"Recording {args.seconds} seconds. Change the thermostat now.", flush=True)
    p = subprocess.run([tool("rtl_sdr"), "-f", str(FREQ), "-s", str(RATE), "-g", str(args.gain),
                        "-n", str(args.seconds * RATE), str(path)], capture_output=True, text=True)
    size = path.stat().st_size if path.exists() else 0
    lost = "lost" in p.stderr.lower()
    if p.returncode or size < need * 0.99:
        sys.exit(f"Recording failed ({size} of {need} bytes):\n{p.stderr[-1500:]}")
    found, msgs, clip = analyse(path)
    path.with_suffix(".meta.json").write_text(json.dumps({
        "started": now.isoformat(timespec="seconds"), "seconds": args.seconds, "gain": args.gain,
        "note": args.note, "samples_lost": lost, "clipped_percent": round(clip, 3),
        "bursts": found, "decoded": [dataclasses.asdict(m) for m in msgs]}, indent=2, ensure_ascii=False) + "\n")
    if lost:
        print("  WARNING: samples were lost. Try another USB port.")
    print(f"  Saved: {path}")


def check(_):
    usb = subprocess.run(["lsusb"], capture_output=True, text=True).stdout
    sticks = [l for l in usb.splitlines() if re.search(r"0bda:28(32|38)", l)]
    if not sticks:
        sys.exit("No RTL-SDR stick found. Is it plugged in?")
    print("Found:", sticks[0])
    try:
        p = subprocess.run([tool("rtl_test"), "-s", str(RATE)], capture_output=True, text=True, timeout=10)
        text = p.stdout + p.stderr
    except subprocess.TimeoutExpired as e:  # rtl_test runs until stopped
        text = "".join(x.decode(errors="replace") if isinstance(x, bytes) else (x or "")
                       for x in (e.stdout, e.stderr))
    print(text.strip())
    if "usb_claim_interface error" in text or "usb_open error" in text:
        sys.exit("FAILED: the stick is busy or not permitted. Unplug it, plug it in again and retry.")
    if "R820T" not in text and "R828D" not in text:
        sys.exit("FAILED: expected an R820T tuner. This may be the wrong model (FC0012 is unsuitable).")
    print("OK: stick and tuner work.")


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = ap.add_subparsers(required=True)
    sub.add_parser("check").set_defaults(run=check)
    p = sub.add_parser("record")
    p.add_argument("name")
    p.add_argument("-t", dest="seconds", type=int, choices=range(5, 1801), metavar="SEC", default=60)
    p.add_argument("-g", dest="gain", type=float, default=GAIN,
                   help="0 = automatic. A gain of 20 misses the weakest room units")
    p.add_argument("--note", default="", help="what the display showed and what you did")
    p.set_defaults(run=record)
    p = sub.add_parser("analyse")
    p.add_argument("file")
    p.set_defaults(run=lambda a: analyse(a.file))
    args = ap.parse_args()
    args.run(args)


if __name__ == "__main__":
    main()
