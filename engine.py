# SPDX-License-Identifier: GPL-3.0-only
"""Turns timed 40 MS/s recordings into a running picture of a 1080p60 HDMI screen.
Test on a file: python engine.py <img40.npz> <set> <out.png> [win]"""
import sys, time, numpy as np
HT, VT, HA, VA = 2200, 1125, 1920, 1080
FS, LO, CPU = 40e6, 2242e6, 240e6
HARM = 15        # which pixel-clock harmonic the LO sits on; set with LO (17 -> LO 2524)
NY, NX = 225, 176


def smooth(a, sy, sx):
    for ax, s in ((-2, sy), (-1, sx)):
        if s > 0:
            r = int(3 * s + 1); k = np.exp(-.5 * (np.arange(-r, r + 1) / s) ** 2); k /= k.sum()
            a = sum(np.roll(a, j - r, ax) * k[j] for j in range(2 * r + 1))
    return a


class Engine:
    def __init__(self, win=32, tau=15.0):
        self.win, self.tau = win, tau; self.hop = max(win // 4, 4); self.reset()
        self.w = np.hanning(win + 1)[:-1].astype(np.float32); self.f = np.fft.fftfreq(win, 1 / FS)

    def reset(self):
        self.pc = None; self.wait = []; self.S = np.zeros((2, self.win, NY * NX)); self.N = np.zeros((2, NY * NX)); self.V = np.zeros((2, VT))
        self.base = None; self.v0 = None; self.sign = None; self.info = {"state": "locking"}; self.n = 0; self.last = None; self.flip = 0; self.seen = 0

    def seconds(self, t):
        """Unwrap (timer us, cycle count) into exact seconds since the first recording."""
        us, cc = t
        if self.last is None: self.c0, self.cut = cc, us * 240 - cc; self.last = True
        return (cc + 2 ** 32 * round((us * 240 - self.cut - cc) / 2 ** 32) - self.c0) / CPU

    def clock(self, X):
        """Find the pixel clock from the comb of line-rate tones round 15 x the clock."""
        N = X.shape[1]; P = sum(np.abs(np.fft.fft((x - x.mean()) * np.hanning(N), 4 * N)) ** 2 for x in X)
        P /= np.convolve(np.r_[P[-200:], P, P[:200]], np.ones(401) / 401, "valid"); P = np.minimum(P, 30)
        K = np.arange(-60, 61); ppm = np.arange(-80, 80, 0.05); q = []
        for d in ppm:
            pc = 148.5e6 * (1 + d * 1e-6); g = HARM * pc + K * pc / HT; g = g[(np.abs(g - LO) > 40e3) & (np.abs(g / 40e6 - np.round(g / 40e6)) > .001)]   # skip the receiver's own spikes
            q.append(P[np.round((g - LO) / FS * 4 * N).astype(int) % (4 * N)].mean())
        i = int(np.argmax(q)); return 148.5e6 * (1 + ppm[i] * 1e-6), ppm[i], q[i] / np.median(q)

    def spectra(self, x):
        n = (len(x) - self.win) // self.hop; st = np.arange(n) * self.hop
        return st, np.abs(np.fft.fft((x - x.mean())[st[:, None] + np.arange(self.win)] * self.w, axis=1)).astype(np.float32) ** 2

    def add(self, caps, times):
        """One block of recordings (about a second)."""
        X = [c[:, 0].astype(np.float32) + 1j * c[:, 1].astype(np.float32) for c in caps]; T = np.array([self.seconds(t) for t in times])
        if self.pc is None:
            self.wait.append((X, T)); Y = sum((a for a, _ in self.wait), [])
            if len(Y) < 70: return
            self.pc, ppm, q = self.clock(np.array(Y)); self.phase, self.t0 = 0.0, T[0]; self.info.update(state="locked", contrast=round(float(q), 2))
            w, self.wait = self.wait, []; self.t0 = w[0][1][0]
            self.refine(w)
            for a, b in w: self.block(a, b)
            return
        self.block(X, T)

    def refine(self, w):
        """Sharpen the clock: the gap between lines must stay put over all the waiting blocks."""
        L = []; TT = np.concatenate([b for _, b in w])
        for x in sum((a for a, _ in w), []):
            st, P = self.spectra(x); q = P[:, np.abs(self.f - (HARM * self.pc - LO)) < 1.9e6].mean(1); L.append(np.minimum(q / np.median(q), 12))
        L = np.array(L); L -= np.median(L); u = TT[:, None] - self.t0 + st / FS; best = (0, 0)
        near = np.arange(-1, 1.01, .03)           # the comb fits equally well one harmonic (30.3 ppm) to either side
        for d in np.concatenate([near + m * 1e6 / (HARM * HT) for m in (-2, -1, 0, 1, 2)]):
            h = ((u * self.pc * (1 + d * 1e-6)) % HT / 20).astype(int); q = np.bincount(h.ravel(), L.ravel(), 110) / np.maximum(np.bincount(h.ravel(), minlength=110), 1); best = max(best, (q.std() / q.mean(), d))
        self.pc *= 1 + best[1] * 1e-6; self.info["steady"] = round(float(best[0]), 2)

    def block(self, X, T):
        sp = [self.spectra(x) for x in X]; st = sp[0][0]; P = np.stack([p for _, p in sp]); f = self.f; self.n += 1
        med = np.median(P, axis=1); b = np.median(med, axis=0); self.base = b if self.base is None else .8 * self.base + .2 * b
        clipf = np.array([np.mean((np.abs(x.real) >= 127) | (np.abs(x.imag) >= 127)) for x in X])   # fraction of saturated samples
        good = (clipf < .02) & (med.mean(1) < 4 * np.median(med.mean(1))); self.seen += len(X)       # drop only clipped or interference-spiked snapshots, not merely bright screen content
        good = good if good.sum() >= max(3, len(X) // 3) else np.ones(len(X), bool)                  # never starve: if too many fail, keep all
        P = np.minimum(P / self.base, 12)[good]; T = T[good]
        pos = self.phase + (T[:, None] - self.t0 + (st + self.win / 2) / FS) * self.pc
        # follow the monitor's clock: keep the bright gap between lines centred on pixel 2060
        near = np.abs(f - (HARM * self.pc - LO)) < 1.9e6; low = P[:, :, near].mean(2); NB = 440
        h = (pos % HT * NB / HT).astype(int); q = np.bincount(h.ravel(), low.ravel(), NB) / np.maximum(np.bincount(h.ravel(), minlength=NB), 1); q -= np.median(q)
        L = 56; box = np.convolve(np.r_[q, q[:L - 1]], np.ones(L), "valid"); j = int(np.argmax(box)); err = ((j + L / 2) * HT / NB - 2060 + HT / 2) % HT - HT / 2
        q0 = box[j] / L / (np.abs(q).mean() + 1e-9)
        dt = max(T[-1] - T[0], .3) + .05
        if self.n <= 2: self.phase -= err; pos -= err
        elif abs(err) < 500 or self.n < 8: self.phase -= .6 * err; self.pc -= .25 * err / dt; pos -= .6 * err
        self.info.update(clock=round(self.pc / 1e6, 6), offset=int(err), gap=round(float(q0), 1), used=f"{int(good.sum())}/{len(X)}")
        # re-anchor time so the numbers stay small
        self.phase = (self.phase + (T[-1] - self.t0) * self.pc) % (HT * VT); self.t0 = T[-1]
        r = pos % (HT * VT); row = (r // HT).astype(int); c = (row * NY // VT) * NX + (r % HT * NX // HT).astype(int)
        k = np.exp(-dt / self.tau); self.S *= k; self.N *= k; self.V *= .9
        act = (r % HT) < HA; self.V[0] += np.bincount(row[act], low[act], VT); self.V[1] += np.bincount(row[act], minlength=VT)
        for h2 in (0, 1):
            s = (np.arange(len(T)) + self.flip) % 2 == h2; cc = c[s].ravel()
            self.N[h2] += np.bincount(cc, minlength=NY * NX)
            for i in range(self.win): self.S[h2, i] += np.bincount(cc, P[s][:, :, i].ravel(), NY * NX)
        self.flip += len(T)

    def picture(self, sy=1.0, sx=1.0):
        """Best single greyscale picture, plus a false-colour one from the three strongest components."""
        if self.pc is None or self.n < 4: return None
        v = self.V[0] / np.maximum(self.V[1], 1)
        # vertical blanking = 45 lines that are all far from a normal picture line, some brighter and some darker
        # (measured: 4 bright, 35 dark, 6 bright), so score the size of the deviation, not its sign
        dev = np.abs(v - np.median(v)) / (np.median(np.abs(v - np.median(v))) + 1e-9)
        cs = np.convolve(np.r_[dev, dev[:44]], np.ones(45), "valid")    # sum of the 45 lines from each row (circular)
        box = cs - .5 * (np.roll(cs, 45) + np.roll(cs, -45))            # stronger than both flanks: rejects wide uniform plateaus
        j = int(np.argmax(box)); self.v0 = (j + 45) % VT
        S = self.S.reshape(2, self.win, NY, NX); N = self.N.reshape(2, 1, NY, NX)
        G = smooth(S, sy, sx) / np.maximum(smooth(N, sy, sx), 1e-6); G = np.roll(G, -int(round(self.v0 * NY / VT)), 2)[:, :, 5:NY * VA // VT - 6, 5:NX * HA // HT - 5]   # keep clear of the bright border
        G = G - G.mean((2, 3), keepdims=True); A, B = G.reshape(2, self.win, -1); r = (A * B).sum(1) / np.sqrt((A ** 2).sum(1) * (B ** 2).sum(1) + 1e-12)
        use = np.where(r > max(.15, .35 * r.max()))[0]; self.info.update(reliability=round(float(r.max()), 2), bins=len(use), vertical=round(float(box[j] / (np.abs(box).mean() + 1e-9)), 2))
        if len(use) < 1: use = np.argsort(r)[-3:]
        M = (A + B)[use] / 2 / ((A - B)[use].std(1, keepdims=True) / 2 + 1e-9); U, _, _ = np.linalg.svd(M @ M.T); U = U[:, :3]
        U = U * np.where(U.sum(0) < 0, -1, 1); C = (U.T @ M).reshape(-1, *G.shape[2:]); out = []
        for a in C: lo, hi = np.percentile(a, (2, 98)); out.append((np.clip((a - lo) / (hi - lo + 1e-9), 0, 1) * 255).astype(np.uint8))
        while len(out) < 3: out.append(np.zeros_like(out[0]))
        return out[0], np.stack(out, -1), r


if __name__ == "__main__":
    from PIL import Image
    z = np.load(sys.argv[1]); k = sys.argv[2]; e = Engine(int(sys.argv[4]) if len(sys.argv) > 4 else 32, tau=20); x, t = z[k], [tuple(int(a) for a in q) for q in z[k + "_t"]]; c = time.time(); log = []
    for i in range(0, len(x), 26): e.add(x[i:i + 26], t[i:i + 26]); log.append(e.info.get("offset"))
    c1 = time.time(); g, col, r = e.picture(); print(k, "win", e.win, e.info, f"processing {(c1-c)/len(x)*26:.2f} s per second of recording, picture {time.time()-c1:.2f} s\n  clock error seen per block (pixels):", log)
    print("  reliability by MHz:", " ".join(f"{(LO+e.f[i])/1e6:.1f}:{r[i]:.2f}" for i in np.argsort(r)[::-1][:8]))
    im = Image.new("RGB", (1940, 540)); im.paste(Image.fromarray(g).resize((960, 540), 3), (0, 0)); im.paste(Image.fromarray(col).resize((960, 540), 3), (980, 0)); im.save(sys.argv[3])
