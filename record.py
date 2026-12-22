# SPDX-License-Identifier: GPL-3.0-only
"""Show pictures on the Linux machine's monitor and make timed recordings of each.
uv run --with numpy --with pyserial python record.py <output> <freq> <picture:seconds> [...]"""
import os, subprocess, sys, time
import numpy as np, leak_test as L

import glob as _glob

def default_port():
    """First USB-serial device that looks like an ESP32-S3, or $TEMPEST_PORT."""
    import os
    p = os.environ.get("TEMPEST_PORT")
    if p: return p
    for pat in ("/dev/cu.usbmodem*", "/dev/ttyACM*", "/dev/ttyUSB*"):
        hits = sorted(_glob.glob(pat))
        if hits: return hits[0]
    return "/dev/ttyACM0"

USAGE = __doc__.strip().splitlines()[-1]
if len(sys.argv) < 4 or sys.argv[1] in ("-h", "--help"):
    sys.exit(USAGE)

HOST = os.environ.get("SRC_HOST")  # the machine driving the monitor, e.g. SRC_HOST=10.0.0.5
if not HOST:
    sys.exit("set SRC_HOST to the machine driving the monitor (ssh target)")
# How to display a picture there. Override SRC_SHOW if your source box differs: the default
# assumes a Wayland session for uid 1000 with this repo checked out in ~/tempest.
SHOW = os.environ.get(
    "SRC_SHOW",
    "XDG_RUNTIME_DIR=/run/user/1000 WAYLAND_DISPLAY=wayland-0 "
    "python3 tempest/show_linux.py tempest/pat_{}.png {}")
out, freq = sys.argv[1], int(sys.argv[2]); b = L.Board(default_port())
b.cmd(f"FREQ {freq}"); b.cmd("BANDWIDTH 0")
levels = {}
for g in range(20, 80, 4):                      # fixed gain: loudest one that stays well below clipping
    b.cmd(f"GAIN MANUAL {g}"); v = [b.capture() for _ in range(3)]
    levels[g] = max(np.sqrt(np.mean(abs(x) ** 2)) for x in v if x is not None)
gain = max((g for g in levels if levels[g] < 32), default=20); b.cmd(f"GAIN MANUAL {gain}")
print("levels", {g: round(float(v)) for g, v in levels.items()}, "-> gain", gain, flush=True)
res = {}
for spec in sys.argv[3:]:
    pic, sec = spec.split(":"); sec = float(sec)
    p = subprocess.Popen(["ssh", "-o", "BatchMode=yes", HOST, SHOW.format(pic, sec + 4)], stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True)
    time.sleep(2.8); t0 = time.time(); c = []; t = []; bad = 0
    while time.time() - t0 < sec:
        time.sleep(np.random.uniform(0, .017))     # random pause: otherwise some screen lines are hardly ever caught
        x = b.capture()
        if x is None: bad += 1; continue
        c.append(np.stack([x.real, x.imag], -1).astype(np.int8)); t.append(b.t)
    alive = p.poll() is None; msg = p.communicate()[0].strip().splitlines()[-1:]
    t = np.array(t, np.int64); off = t[0, 1] - t[0, 0] * 240
    cyc = t[:, 1] + 2 ** 32 * np.round((t[:, 0] * 240 + off - t[:, 1]) / 2 ** 32).astype(np.int64)
    err = cyc - t[:, 0] * 240 - off
    print(f"{pic}: {len(c)} recordings, {bad} bad, shown to the end {alive} {msg}; timer vs cycle counter spread {err.min()/240:.2f} to {err.max()/240:.2f} us", flush=True)
    res[pic] = np.array(c); res[pic + "_cyc"] = cyc
b.cmd("RELEASE"); np.savez(out, freq=freq, **res)
