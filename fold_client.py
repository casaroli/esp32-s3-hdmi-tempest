# SPDX-License-Identifier: GPL-3.0-only
"""Drive the on-chip 4-point spectral fold (FOLD4) and rebuild the screen from the grid.
Locks the HDMI pixel clock with engine.py over USB, then the chip folds thousands of
snapshots into a small PSRAM grid; only that grid crosses USB. Calibration-free.

  uv run --with numpy --with pillow --with pyserial python fold_client.py <out.png> [--bursts N] [--chunks C]
"""
import os, argparse, struct, sys, time
import numpy as np
from PIL import Image
import engine as E, leak_test as L

import glob as _glob

def default_port():
    """First USB-serial device that looks like an ESP32-S3, or $TEMPEST_PORT."""
    p = os.environ.get("TEMPEST_PORT")
    if p: return p
    for pat in ("/dev/cu.usbmodem*", "/dev/ttyACM*", "/dev/ttyUSB*"):
        hits = sorted(_glob.glob(pat))
        if hits: return hits[0]
    return "/dev/ttyACM0"



HT, VT, HA, VA = E.HT, E.VT, E.HA, E.VA
NY, NX = 225, 592          # 3.72 px/cell. 133200 cells -> 9.6 MB PSRAM, fits the 16 MB part.
ap = argparse.ArgumentParser()
ap.add_argument("out")          # image to write; a bare name gets .png
ap.add_argument("--port", default=default_port())
ap.add_argument("--bursts", type=int, default=1200); ap.add_argument("--chunks", type=int, default=10)
# 1200 bursts (~5 s wall) is the measured fidelity peak against known screen content.
# More is WORSE: corr vs truth 0.699 @600, 0.767 @1200, 0.690 @2400, 0.587 @4800 --
# the monitor decoheres past ~5 s. Split-half r stays ~0.92 throughout and cannot see it.
ap.add_argument("--gain", type=int, default=74)
ap.add_argument("--bw", type=int, default=0)   # analog filter width (0 = widest, 69 MHz)
ap.add_argument("--lo", type=int, default=2599)        # see live_fold.py: the best point
# DRIFTS, so this default is only a starting guess - sweep before trusting it.
# Two things measured here that still hold: run-to-run sd is ~0.055, so differences under
# ~0.1 need repeats before they mean anything (a one-off sweep once showed 2524 beating 2227
# at 0.836 vs 0.729, which 3x repeats reversed: 2227 mean 0.785 sd 0.055 vs 2524 mean 0.618
# sd 0.278). And reliability ranks a smeared frame ABOVE a crisp one, so never rank by it.
ap.add_argument("--lock-lo", type=int, default=2227)   # harmonic to LOCK the clock on
ap.add_argument("--fixed", action="store_true")        # force fixed clock (no PLL refine)
a = ap.parse_args(); a2 = a
if not os.path.splitext(a.out)[1]: a.out += ".png"   # PIL needs an extension
# Lock the clock on the harmonic where the engine locks well, then retune to fold on the
# harmonic that carries the best signal. Locking directly on the 17th gives a poorer clock
# (r 0.453 vs 0.622) and a much worse picture (truth 0.494 vs 0.836).
E.FS, E.LO, E.HARM = 80e6, a2.lock_lo * 1e6, int(round(a2.lock_lo / 148.5))


def read_exact(s, n):
    """Patient bulk read: ~5.7 MB at 2 Mbaud takes ~30 s. Tolerate brief gaps, fail only on a real stall."""
    old = s.timeout; s.timeout = 5.0; buf = bytearray(); stalls = 0
    while len(buf) < n:
        d = s.read(n - len(buf))
        if d: buf += d; stalls = 0
        else:
            stalls += 1
            if stalls >= 6: s.timeout = old; raise RuntimeError(f"stalled at {len(buf)}/{n} bytes")
    s.timeout = old; return bytes(buf)


b = L.Board(a.port); b.cmd(f"FREQ {a2.lock_lo}"); b.cmd(f"BANDWIDTH {a.bw}"); b.cmd(f"GAIN MANUAL {a.gain}")

# 1. lock the clock with the proven engine over USB
print("locking pixel clock...", flush=True)
e = E.Engine(32, tau=1e9); last_cc = [0]
while e.pc is None:
    X, T = [], []
    for _ in range(80):
        x = b.capture(rate=0)
        if x is not None: X.append(np.stack([x.real, x.imag], -1).astype(np.int8)); T.append(b.t); last_cc[0] = b.t[1]
    e.add(X, T)
# Host-side type-II phase-locked loop. The chip phases each burst as
# phase_ref + (cc-ref_cyc)*rate. A phase STEP between chunks makes a comb; a noisy
# RATE makes a smooth smear. So we never step the phase (phase is pure forward
# integration, always continuous) and instead feed the measured phase error into the
# RATE as an integral correction. The rate self-converges to the true (drifting)
# monitor clock, rejecting the ~0.5 ppm per-chunk estimate noise, and the single
# on-chip grid stays coherent over an arbitrarily long run.
KP, KI = 0.10, 0.06                                        # proportional (phase) + integral (rate) loop gains
rate = 1.0 / (HT * VT / e.pc * 240e6)                      # frame fractions per CPU cycle
ref_cyc = int(last_cc[0]) & 0xffffffff
ph_ref = (e.phase % (HT * VT)) / (HT * VT)
print(f"locked {e.pc/1e6:.6f} MHz", flush=True)

FIXED = (a2.lo != a2.lock_lo) or a2.fixed        # cannot refine without retuning back; ~5 s stays coherent
if FIXED: b.cmd(f"FREQ {a2.lo}")
b.cmd("RESETFOLD4")
per = max(1, a.bursts // a.chunks); t0 = time.time(); folded = 0
for c in range(a.chunks):
    inc_cyc = int(round(rate * 2**48)) & 0xffffffff        # Q48 frac/cycle for the chip
    ph_ref_q32 = int(round((ph_ref % 1.0) * 2**32)) & 0xffffffff
    r = b.cmd(f"FOLD4 {NY} {NX} {VT} {inc_cyc} {ref_cyc} {ph_ref_q32} 0 {per}").split()
    folded += int(r[4])
    if FIXED:
        print(f"  chunk {c+1}/{a.chunks}: {r[1]} bursts {int(r[3])/1e6:.2f}s  (fixed clock, LO {a2.lo})", flush=True)
        continue
    X, T = [], []                                   # refine over USB
    for _ in range(32):
        x = b.capture(rate=0)
        if x is not None: X.append(np.stack([x.real, x.imag], -1).astype(np.int8)); T.append(b.t); last_cc[0] = b.t[1]
    e.add(X, T)
    new_ref = int(last_cc[0]) & 0xffffffff
    dcyc = (new_ref - ref_cyc) & 0xffffffff                # cycles since last ref
    ph_pred = ph_ref + dcyc * rate                         # integrate at current rate (NO phase step)
    measured = (e.phase % (HT * VT)) / (HT * VT)
    err = ((measured - ph_pred + 0.5) % 1.0) - 0.5         # wrap to [-0.5, 0.5] frame
    outlier = abs(err) > 0.02                              # >~44 px: a bad engine refine, not real drift
    if not outlier:
        rate += KI * err / dcyc                            # feed phase error into the RATE (smooth, no step)
    ph_ref = ph_pred; ref_cyc = new_ref                    # phase stays exactly continuous (never stepped)
    print(f"  chunk {c+1}/{a.chunks}: {r[1]} bursts {int(r[3])/1e6:.2f}s  err {err*2200:+.1f}px{' SKIP' if outlier else ''}  rate {1/rate/240e6*1e3:.5f}us/frame", flush=True)
print(f"folded {folded} hops on-chip in {time.time()-t0:.1f} s", flush=True)

# 3. retrieve the grid
b.s.write(b"SHIPFOLD4\n"); head = b.s.readline().decode().split()
assert head[0] in ("FOLD4DATA", "FOLD4DATA32"), head
ny, nx, nb = int(head[1]), int(head[2]), int(head[3]); ncell = ny * nx
wsum = 4 if head[0] == "FOLD4DATA32" else 8   # chip accumulates in uint32 now
raw = read_exact(b.s, 2 * ncell * nb * wsum + 2 * ncell * 4)
import zlib
if f"{zlib.crc32(raw):08x}" != head[4]: print("WARNING: CRC mismatch", head[4], f"{zlib.crc32(raw):08x}")
sums = np.frombuffer(raw[:2*ncell*nb*wsum], np.uint32 if wsum == 4 else np.uint64).reshape(2, ncell, nb).transpose(0, 2, 1).astype(np.float64)
cnts = np.frombuffer(raw[2*ncell*nb*wsum:], np.uint32).reshape(2, ncell).astype(np.float64)
b.cmd("RELEASE")
np.savez_compressed(a.out.replace(".png", "_grid.npz"), sums=sums, cnts=cnts, ny=ny, nx=nx, nb=nb)
print("saved grid", a.out.replace(".png", "_grid.npz"), flush=True)


def roll_blank(G, axis, span_lines, period):
    """Find the blanking band (lines most unlike a normal picture line) on this axis, roll it to the end."""
    v = G.mean((0, 1)).mean(1 - (axis - 2)) if axis == 2 else G.mean((0, 1)).mean(0)
    dev = np.abs(v - np.median(v)); w = max(1, round(len(v) * span_lines / period))
    cs = np.convolve(np.r_[dev, dev[:w-1]], np.ones(w), "valid")
    box = cs - .5 * (np.roll(cs, w) + np.roll(cs, -w)); j = int(np.argmax(box))
    return np.roll(G, -((j + w) % len(v)), axis)


G = (sums / np.maximum(cnts[:, None], 1)).reshape(2, nb, ny, nx)
G = roll_blank(G, 2, 45, VT)[:, :, :ny * VA // VT, :]
G = roll_blank(G, 3, 280, HT)[:, :, :, :nx * HA // HT]
G = E.smooth(G, 0.0, 0.6); G = G - G.mean((2, 3), keepdims=True)   # swept against truth: sy0 sx0.6
G = G[:, :, 5:-6, 5:-5]; A, B = G.reshape(2, nb, -1)
r = (A * B).sum(1) / np.sqrt((A ** 2).sum(1) * (B ** 2).sum(1) + 1e-12)
use = np.where(r > max(.15, .35 * r.max()))[0]
if len(use) < 1: use = np.argsort(r)[-3:]
sd = (A - B)[use].std(1, keepdims=True) / 2 + 1e-9; M = (A + B)[use] / 2 / sd
U = np.linalg.svd(M @ M.T)[0][:, 0]; U *= np.sign(U.sum())
img = (U @ M).reshape(G.shape[2:])

print(f"reliability {r.max():.3f}, bins used {len(use)}, empty cells {100*np.mean(cnts.sum(0)==0):.1f}%")
lo, hi = np.percentile(img, (2, 99.5)); u = (np.clip((img - lo) / (hi - lo + 1e-9), 0, 1) * 255).astype(np.uint8)
Image.fromarray(u).resize((960, 540), Image.BICUBIC).save(a.out); print("saved", a.out)
