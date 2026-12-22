# SPDX-License-Identifier: GPL-3.0-only
"""Detect a monitor's HDMI leakage with an ESP32-S3 running ESPARGOS esp-sdr (receive only).

  uv run --with numpy --with pyserial python leak_test.py capture stripes --freq 2227 --n 200
  uv run --with numpy python leak_test.py compare black.npz stripes.npz unplugged.npz
  uv run --with numpy python leak_test.py selftest

Score: the correlation of the signal with itself one to six screen lines later (1080p60: 14.815 us),
compared with nearby delays, for every plausible line rate. 1080p60 is 67.5 kHz (66.6 with reduced blanking).
Compare with the noise-only score: a leak needs a clearly higher score at a sensible, repeatable rate.
"""
import argparse, random, sys, time, zlib
import numpy as np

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


FS = 80e6
LINE_HZ = 148.5e6 / 2200          # 1080p60: 2200 pixel clocks per line, 67.5 kHz


def save(path, **sets):
    """Raw 8-bit I/Q, not compressed: noise does not compress and trying is slow."""
    np.savez(path, **{k: np.stack([v.real, v.imag], -1).astype(np.int8) if np.iscomplexobj(v) else v for k, v in sets.items()})


def load(path, key="caps"):
    v = np.load(path)[key]
    return v if np.iscomplexobj(v) else v[..., 0].astype(np.float32) + 1j * v[..., 1].astype(np.float32)


class Board:
    def __init__(self, port):
        import serial
        self.s = serial.Serial()
        self.s.port, self.s.baudrate, self.s.timeout = port, 2000000, 3
        self.s.dtr = self.s.rts = False
        self.s.open()
        time.sleep(2.5)
        self.s.reset_input_buffer()
        nonce = f"{int(time.time())}"
        self.s.write(f"\nSYNC {nonce}\n".encode())
        end = time.time() + 5
        while time.time() < end:
            if self.s.readline().strip().endswith(nonce.encode()):
                return
        raise SystemExit("board does not answer SYNC: is esp-sdr flashed?")

    def cmd(self, text):
        self.s.write((text + "\n").encode())
        r = self.s.readline().decode(errors="replace").strip()
        if not r or r.startswith("ERR"):
            raise SystemExit(f"{text!r} -> {r!r}")
        return r

    def capture(self, n=16380, rate=0):
        time.sleep(random.uniform(0, 0.017))   # dither up to one frame so snapshots don't lock to a frame-phase lattice; decorrelated phases let the memory fill every row
        head = self.cmd(f"CAP16 {n} {rate}").split()
        raw = self.s.read(2 * n)
        if head[0] != "DATA" or len(raw) != 2 * n or zlib.crc32(raw) != int(head[2], 16):
            return None
        self.t = (int(head[4]), int(head[5])) if len(head) > 5 else None   # start: timer us, CPU cycles
        d = np.frombuffer(raw, np.int8).reshape(-1, 2).astype(np.float32)
        return d[:, 0] - 1j * d[:, 1]


def line_acf(x):
    """Autocorrelation of the raw I/Q. A still picture repeats exactly on each line, so this adds up over snapshots."""
    x = x - x.mean()
    n = len(x)
    f = np.fft.fft(x, 2 * n)
    a = np.fft.ifft(np.abs(f) ** 2)[:n] / (n - np.arange(n))
    return a / a[0].real if a[0].real > 0 else a


def score(caps):
    """Search line rates from 30 to 140 kHz, using one to six lines later. Returns (best score, line rate in kHz)."""
    a = np.mean([line_acf(x) for x in caps], axis=0)
    n = len(a)
    # local level of the correlation around each delay
    m = np.convolve(np.abs(a) ** 2, np.ones(401) / 401, "same")
    z = np.abs(a) / np.sqrt(m)
    lags = np.arange(FS / 140e3, FS / 30e3, 0.25)
    tot = np.zeros(len(lags))
    for k in range(1, 7):
        i = np.round(k * lags).astype(int)
        tot += np.max([z[np.clip(i + d, 0, n - 1)] for d in (-1, 0, 1)], axis=0)
    # half the true rate scores as well as the true one, so take the highest rate that is nearly as good
    first = int(np.argmax(tot > 0.85 * tot.max()))
    j = first + int(np.argmax(tot[first:first + 5]))
    return tot[j] / 6, FS / lags[j] / 1e3


def report(name, caps):
    rms = np.sqrt(np.mean(np.abs(caps) ** 2))
    clip = np.mean((np.abs(caps.real) >= 127) | (np.abs(caps.imag) >= 127))
    sc, rate = score(caps)
    print(f"{name:24s} snapshots {len(caps):4d}  level {rms:6.1f}  clipped {100*clip:5.2f} %  line score {sc:5.1f} at {rate:6.2f} kHz")


def fake(n, amp, seed):
    """Noise plus a repeating line pattern, buried well below the noise."""
    r = np.random.default_rng(seed)
    t = np.arange(16380) / FS
    pat = r.normal(size=(2200, 2)) @ [1, 1j]
    out = []
    for _ in range(n):
        idx = ((t + r.uniform(0, 1 / LINE_HZ)) * 148.5e6).astype(int) % 2200
        out.append(10 * (r.normal(size=t.size) + 1j * r.normal(size=t.size)) + 10 * amp * pat[idx])
    return np.array(out, np.complex64)


if __name__ == "__main__":
    ap = argparse.ArgumentParser()
    sub = ap.add_subparsers(dest="do", required=True)
    c = sub.add_parser("capture")
    c.add_argument("name"); c.add_argument("--port", default=default_port())
    c.add_argument("--freq", type=int, default=2227); c.add_argument("--n", type=int, default=200)
    c.add_argument("--gain", type=int, help="manual gain index; default is automatic")
    m = sub.add_parser("compare"); m.add_argument("files", nargs="+")
    sub.add_parser("selftest")
    a = ap.parse_args()
    if a.do == "capture":
        b = Board(a.port)
        print(b.cmd("INFO"), "|", b.cmd("LIMITS?"))
        b.cmd(f"FREQ {a.freq}"); b.cmd("BANDWIDTH 0")
        b.cmd("GAIN HARDWARE" if a.gain is None else f"GAIN MANUAL {a.gain}")
        got = [x for x in (b.capture() for _ in range(a.n)) if x is not None]
        b.cmd("RELEASE")
        if not got:
            raise SystemExit("no valid snapshots")
        caps = np.array(got, np.complex64)
        save(a.name + ".npz", caps=caps, freq=a.freq)
        report(a.name, caps)
    elif a.do == "compare":
        for f in a.files:
            report(f, load(f))
    else:
        report("noise only", fake(100, 0, 1))
        report("leak 10 dB below noise", fake(100, 0.316, 2))
        report("leak 15 dB below noise", fake(100, 0.178, 3))
        report("leak 25 dB below noise", fake(100, 0.056, 4))
