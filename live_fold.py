# SPDX-License-Identifier: GPL-3.0-only
"""Live view driven by ON-CHIP folding. ~12x faster to a clean image than streaming raw IQ.

  uv run --with numpy --with pillow --with pyserial python live_fold.py [--lo 2599] [--bursts 600]

Then open http://127.0.0.1:8766

Why: over USB the host gets ~20 bursts/s, so 600 bursts would take ~30 s to stream. The chip
folds the same 600 bursts in ~2.3 s and only the finished grid crosses USB. The default point
(LO 2599, BW 40) is a starting guess, not a universal best -- the sweep on startup finds the
one that works now, because the strongest point drifts over hours.
"""
import argparse, io, json, threading, time, zlib
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import numpy as np
from PIL import Image
import engine as E, leak_test as L

HT, VT, HA, VA = E.HT, E.VT, E.HA, E.VA
ap = argparse.ArgumentParser()
ap.add_argument("--port", default=None)   # None -> auto-detect, or $TEMPEST_PORT
ap.add_argument("--lo", type=int, default=2599)        # fold here. NOT a universal best:
# the strongest point DRIFTS over hours as the cable, board and room move and warm.
# Measured here: 1930 was the best point one afternoon and ranked 23rd of 33 by that
# evening, when 2599 measured best. Run the startup sweep and pick by eye.
ap.add_argument("--lock-lo", type=int, default=2227)   # lock the clock here (reliable)
ap.add_argument("--bursts", type=int, default=600)
# SHORT folds are SHARPER. The chip phases each burst as ph+(cc-ref)*inc from one locked
# clock, so a clock error of d Hz smears d*fold_seconds pixels. Locks vary ~+-20 Hz, so a
# 10 s fold (2400 bursts) smears ~180 px -- visibly, and it is the "timer smear" look.
# 600 bursts = 2.7 s is crisp. NOTE: reliability RANKS THE SMEARED ONE HIGHER (0.765 vs
# 0.536) because a uniform smear is perfectly consistent -- do not tune this by that number.
ap.add_argument("--gain", type=int, default=74)
ap.add_argument("--bw", type=int, default=40)  # analog filter MHz (0 = widest, 69). Swept at startup.
ap.add_argument("--http", type=int, default=8766)
ap.add_argument("--lock-secs", type=float, default=20.0)
ap.add_argument("--no-sweep", action="store_true")  # skip the startup LOxBW sweep
ap.add_argument("--change-sim", type=float, default=0.15)  # below this, the screen changed
# Calibrated, not guessed: a real page change measures sim ~= -0.01, while two folds of
# the SAME screen measure 0.29-0.55. 0.35 sat inside the same-screen band, so it reset
# the accumulator every cycle, pinned it at one fold, and every frame then failed
# min_rel -- the viewer served one frozen image for every page. 0.15 separates them.
ap.add_argument("--hoff", type=int, default=-13)   # calibrated column offset
ap.add_argument("--acc", type=int, default=6)   # folds averaged together; 1 = off
ap.add_argument("--min-rel", type=float, default=0.35)  # discard cycles below this: good cycles
                                                       # measure 0.73-0.85, bad ones ~0.28, so the
                                                       # split is clean and a bad fold never reaches
                                                       # the screen -- the last good frame stays up.
ap.add_argument("--truth", default=None)  # optional: score against a known screen
a = ap.parse_args()
NY, NX = 225, 592            # SAME as the batch fold. 352 was chosen to halve the ship time,
                             # justified by a grid test done on the ENGINE path -- which does
                             # not carry over: on the FOLD path 352 is visibly blurrier (half
                             # the horizontal cells). With 8-bit shipping the extra costs ~2 s.
E.FS = 80e6
now = {"png": b"", "thumbs": {}, "info": {"state": "starting"}, "id": 0}
cfg = {"lo": None, "bw": None, "sweep": not a.no_sweep, "acc": a.acc}   # sweep=True -> scan the points, then settle
sweep = {"rows": [], "busy": False, "done": False}
# Every point is folded with the SAME burst count, so smear is identical across them and
# reliability differences reflect signal, not fold length. Even so, do not rank by it:
# measured on this sweep it put a faint, low-contrast point on top (see the worker() note
# below). It is also NOT comparable across fold durations.
SWEEP_LOS = [1930, 2005, 2079, 2153, 2227, 2302, 2376, 2450, 2524, 2599, 2673]
SWEEP_BWS = [0, 40, 25]        # widest / 40 / 25 MHz; 16 and 13 starve the signal


def read_exact(s, n):
    old = s.timeout; s.timeout = 5.0; buf = bytearray(); st = 0
    while len(buf) < n:
        d = s.read(n - len(buf))
        if d: buf += d; st = 0
        else:
            st += 1
            if st >= 6: s.timeout = old; raise RuntimeError(f"ship stalled {len(buf)}/{n}")
    s.timeout = old; return bytes(buf)


LAST_ROLL = {"v": 0, "h": 0}


def vblank_roll(A, ny, lim=40):
    """Vertical framing: trust the PHASE, let the picture only refine it locally.

    params() already puts row 0 at the frame start, using frame_origin() measured at the
    LOCK harmonic -- where the vblank reads +4.62 against 0.51 of noise, i.e. a strong,
    content-independent cue. Letting an image detector then search the WHOLE frame threw
    that away and let it pick a wrong band: pat_demo (mostly black) has quiet windows that
    rival the blanking, so the frame wrapped a third of a screen with the title at the
    bottom, intermittently, while the real pages framed fine.

    So search only +-lim rows around the phase's answer. Both image cues are needed inside
    that window: edge-pairs alone lose to text lines, quietness alone loses to large flat
    areas. Blanking is the band that is quiet AND bounded by two sharp edges a known
    distance apart."""
    v = A.std(1)                                   # picture variation per row
    m = A.mean(1)
    n = len(v); w = max(1, int(round(n * (VT - VA) / VT)))
    quiet = np.convolve(np.r_[v, v[:w - 1]], np.ones(w), "valid") / w
    quiet = -(quiet - quiet.mean()) / (quiet.std() + 1e-9)
    g = np.abs(m - np.roll(m, 1))
    pair = g + np.roll(g, -w)
    pair = (pair - pair.mean()) / (pair.std() + 1e-9)
    score = quiet + pair
    rolls = (-(np.arange(n) + w)) % n              # roll each candidate would produce
    signed = np.where(rolls > n // 2, rolls - n, rolls)
    score = np.where(np.abs(signed) <= lim, score, -np.inf)   # stay near the phase
    c = int(np.argmax(score))
    return (-(c + w)) % n



def hblank_roll(A, nx, lim=30):
    """Columns: edge pairs, but constrained near the phase's own HSYNC anchor.

    A free search alternated between the two edges of the blanking pair -- measured rolls of
    +34 and -40 on consecutive cycles, 74 apart, i.e. one blanking width (75 columns). Both
    edges score well; only the far one is the start of active video. The engine already
    anchors HSYNC, so restrict the search to +-lim (< half a blanking width) around that
    answer and the ambiguity cannot be chosen."""
    prof = A.mean(0)
    n = len(prof)
    g = np.abs(prof - np.roll(prof, 1))
    g = g - g.mean()
    w = max(1, int(round(n * (HT - HA) / HT)))
    pair = g + np.roll(g, -w)
    rolls = (-(np.arange(n) + w)) % n
    signed = np.where(rolls > n // 2, rolls - n, rolls)
    pair = np.where(np.abs(signed) <= lim, pair, -np.inf)
    c = int(np.argmax(pair))
    return (-(c + w)) % n



def roll_grid(sums, cnts, ny, nx, nb, vr=None, hr=None):
    """Framed + cropped grid, BEFORE any denoising.

    Split out so folds from different cycles can be accumulated in a common frame. Averaging
    finished images would be worse: the SVD denoiser works far better on higher-SNR input
    than its output does under averaging."""
    G = (sums / np.maximum(cnts[:, None], 1)).reshape(2, nb, ny, nx)
    A = G.mean((0, 1))
    vr = (vblank_roll(A, ny) if vr is None else vr) % ny
    hr = (hblank_roll(A, nx) if hr is None else hr) % nx
    LAST_ROLL["v"] = int(vr if vr <= ny // 2 else vr - ny)
    LAST_ROLL["h"] = int(hr if hr <= nx // 2 else hr - nx)
    # NB: a guard band here (cropping a full extra blanking width) was tried and reverted:
    # it cost pat_demo 0.690 -> 0.342, because changing the image size shifts how the truth
    # is resized onto it. The residual bright edge is handled in the change detector instead.
    G = np.roll(G, vr, 2)[:, :, :ny * VA // VT, :]
    return np.roll(G, hr, 3)[:, :, :, :nx * HA // HT]


def align_to(a, b, lim=6):
    """Integer (dy, dx) bringing image a onto image b, plus the normalised peak correlation.

    The peak doubles as a CHANGE DETECTOR. Without it a stale accumulator keeps showing the
    previous screen: measured, after the page changed, 8 cycles of exponential averaging
    still rendered the old page, and aligning the new content against the old made it worse.
    """
    A = a - a.mean(); B = b - b.mean()
    cc = np.fft.irfft2(np.fft.rfft2(A) * np.conj(np.fft.rfft2(B)), A.shape)
    cc = cc / (np.sqrt((A ** 2).sum() * (B ** 2).sum()) + 1e-12)
    mk = np.zeros(cc.shape, bool)
    mk[:lim + 1, :lim + 1] = mk[:lim + 1, -lim:] = True
    mk[-lim:, :lim + 1] = mk[-lim:, -lim:] = True
    masked = np.where(mk, cc, -np.inf)
    iy, ix = np.unravel_index(np.argmax(masked), cc.shape)
    dy = iy - cc.shape[0] if iy > cc.shape[0] // 2 else iy
    dx = ix - cc.shape[1] if ix > cc.shape[1] // 2 else ix
    return -int(dy), -int(dx), float(cc[iy, ix])


def centre_of(x, f=0.7):
    """Middle fraction f of an image, away from the blanking edges."""
    h, w = x.shape
    y0, x0 = int(h * (1 - f) / 2), int(w * (1 - f) / 2)
    return x[y0:h - y0, x0:w - x0]


def denoise(G):
    """Split-half SVD denoiser: bins that agree between the A/B halves carry picture."""
    G = E.smooth(G, 0.0, 0.6); G = G - G.mean((2, 3), keepdims=True)
    G = G[:, :, 5:-6, 5:-5]; A, B = G.reshape(2, G.shape[1], -1)
    r = (A * B).sum(1) / np.sqrt((A ** 2).sum(1) * (B ** 2).sum(1) + 1e-12)
    use = np.where(r > max(.15, .35 * r.max()))[0]
    if len(use) < 1: use = np.argsort(r)[-3:]
    M = (A + B)[use] / 2 / ((A - B)[use].std(1, keepdims=True) / 2 + 1e-9)
    U = np.linalg.svd(M @ M.T)[0][:, 0]; U *= np.sign(U.sum())
    return (U @ M).reshape(G.shape[2:]), float(r.max()), len(use)


def rebuild(sums, cnts, ny, nx, nb):
    return denoise(roll_grid(sums, cnts, ny, nx, nb))


def frame_origin(e):
    """Which line the frame starts on, measured at the LOCK harmonic.

    At a midpoint LO the vblank is undetectable in the folded data -- measured on a real
    grid, the blanking band reads +0.63 against a frame-typical 0.68, i.e. below its own
    noise. At the lock harmonic (2227) the same band reads +4.62 against 0.51. So the frame
    origin is measured where it is actually visible and carried to the chip in the phase,
    instead of being guessed from an image that does not contain it."""
    v = e.V[0] / np.maximum(e.V[1], 1)
    med = np.median(v); mad = np.median(np.abs(v - med)) + 1e-9
    dev = np.abs(v - med) / mad
    cs = np.convolve(np.r_[dev, dev[:44]], np.ones(45), "valid")
    box = cs - .5 * (np.roll(cs, 45) + np.roll(cs, -45))
    return float((int(np.argmax(box)) + 45) % VT)      # first active line


def params(e, last):
    """Phase reference for the chip. ref_cyc is a 32-bit 240 MHz counter: it WRAPS every
    17.9 s, so this must be refreshed immediately before every fold. Reusing one reference
    across cycles silently corrupts the phase and the picture collapses."""
    pc = e.pc
    v0 = frame_origin(e)
    frac = ((e.phase % (HT * VT)) / (HT * VT) - v0 / VT) % 1.0   # put row 0 at the frame start
    return (int(round(2 ** 48 / (HT * VT / pc * 240e6))) & 0xffffffff,
            int(last) & 0xffffffff,
            int(round(frac * 2 ** 32)) & 0xffffffff, pc)


def feed(b, e, n):
    """Capture n bursts at the lock harmonic and hand them to the engine.

    If the engine was given a known clock (e.pc preset), engine.add() skips its lock branch
    -- the ONLY place it initialises .phase/.t0 -- so block() would fault on a missing
    attribute. Seed them from the first capture's timestamp."""
    X, T, last = [], [], 0
    for _ in range(n):
        x = b.capture(rate=0)
        if x is not None:
            X.append(np.stack([x.real, x.imag], -1).astype(np.int8)); T.append(b.t); last = b.t[1]
    if not X:
        return last
    if e.pc is not None and not hasattr(e, "phase"):
        e.phase = 0.0
        e.t0 = e.seconds(T[0])
    e.add(X, T)
    return last


def one_shot(b, lo, bw, inc, ref, ph):
    """Fold once at (lo,bw) and return (reliability, thumbnail png)."""
    b.cmd(f"BANDWIDTH {bw}"); b.cmd(f"FREQ {lo}")
    b.cmd("RESETFOLD4")
    for _ in range(max(1, a.bursts // 120)):
        b.cmd(f"FOLD4 {NY} {NX} {VT} {inc} {ref} {ph} 0 120")
    b.s.write(b"SHIPFOLD8\n"); head = b.s.readline().decode().split()
    if head[0] != "FOLD8DATA": raise RuntimeError(f"ship: {head}")
    ny, nx, nb = int(head[1]), int(head[2]), int(head[3]); nc = ny * nx
    scale = np.array([float(v) for v in head[5:13]], float).reshape(2, nb)
    raw = read_exact(b.s, 2 * nc * nb + 2 * nc * 2)
    q = np.frombuffer(raw[:2*nc*nb], np.uint8).reshape(2, nc, nb).transpose(0, 2, 1).astype(np.float64)
    cnts = np.frombuffer(raw[2*nc*nb:], np.uint16).reshape(2, nc).astype(np.float64)
    img, rel, _ = rebuild(q * (scale[:, :, None] / 255.0), cnts, ny, nx, nb)
    lo_, hi_ = np.percentile(img, (1, 99))
    u = (np.clip((img - lo_) / (hi_ - lo_ + 1e-9), 0, 1) * 255).astype(np.uint8)
    buf = io.BytesIO(); Image.fromarray(u).resize((288, 162), Image.LANCZOS).save(buf, "PNG")
    return rel, buf.getvalue()


def worker():
    truth = None
    try:
        t = Image.open(a.truth).convert('L')
        truth = np.asarray(t.resize((NX * HA // HT - 10, NY * VA // VT - 11), Image.BOX), float)
    except Exception: pass
    while True:
        try:
            b = L.Board(a.port or L.default_port()); b.cmd(f"GAIN MANUAL {a.gain}")
            if cfg["lo"] is None: cfg["lo"] = a.lo
            if cfg["bw"] is None: cfg["bw"] = a.bw
            cyc = 0; acc = None; acc_n = 0; low = 0; sim = 1.0
            E.LO, E.HARM = a.lock_lo * 1e6, int(round(a.lock_lo / 148.5))
            # ---- Initial warm-up lock, for a quick status line before the first sweep ----
            # This lock is NOT carried into the loop: each cycle re-locks from scratch (see
            # the "FULL LOCK EVERY CYCLE" note below -- carrying a clock across cycles was
            # tried and measured worse). It just gives the user a "locked NNN MHz" line to
            # look at while the startup sweep, which can take minutes, runs.
            # Measured: the clock converges in ~8 s, after which the per-block estimate
            # wanders +-17 Hz (0.114 ppm) = 47 px of smear across a 2.8 s fold.
            b.cmd("BANDWIDTH 0"); b.cmd(f"FREQ {a.lock_lo}")
            e = E.Engine(32, tau=1e9); e.hop = 8
            now["info"] = {"state": f"locking once, ~{int(a.lock_secs)} s, for a tight clock"}
            last = 0; t_lock = time.time(); ests = []; cycles_since_lock = 0
            while e.pc is None or time.time() - t_lock < a.lock_secs:
                for _ in range(3):      # one block anchors to +-900 px; three to +-50.
                    last = feed(b, e, 26)   # measured convergence, 2026-12-22
                if e.pc: ests.append(e.pc)
            pc_s = float(np.median(ests[-10:])) if ests else e.pc    # median: outlier-robust
            spread = (max(ests[-10:]) - min(ests[-10:])) if len(ests) > 1 else 0.0
            now["info"] = {"state": f"locked {pc_s/1e6:.6f} MHz, spread {spread:.0f} Hz"}
            while True:
                if cfg["sweep"]:
                    sweep["busy"] = True; sweep["rows"] = []
                    now["info"] = {"state": "sweeping tuning points"}
                    tot = len(SWEEP_LOS) * len(SWEEP_BWS); done = 0
                    for lo in SWEEP_LOS:
                        for bw0 in SWEEP_BWS:
                            try:
                                # lock per point: ref_cyc wraps at 17.9 s, so one lock cannot
                                # safely cover several folds
                                b.cmd("BANDWIDTH 0"); b.cmd(f"FREQ {a.lock_lo}")
                                e = E.Engine(32, tau=1e9); e.hop = 8; last = 0
                                while e.pc is None: last = feed(b, e, 80)
                                inc, ref, ph, _ = params(e, last)
                                rel, thumb = one_shot(b, lo, bw0, inc, ref, ph)
                            except Exception:
                                rel, thumb = -1.0, b""
                            done += 1
                            sweep["rows"].append({"lo": lo, "bw": bw0, "rel": round(rel, 3)})
                            now["thumbs"][f"{lo}_{bw0}"] = thumb
                            now["info"] = {"state": f"sweeping {done}/{tot}: {lo} MHz, BW {bw0 or 'wide'}",
                                           "sweep": sweep["rows"], "lo": cfg["lo"], "bw": cfg["bw"]}
                    # DO NOT auto-select by reliability. Measured on this very sweep: it
                    # ranked LO 2079 top (0.931) -- faint and low contrast -- while LO 2005,
                    # the only point with all five lines crisply readable, came 5th (0.644).
                    # Reliability measures half-grid agreement, which a uniform smear also
                    # has. Pick from the gallery by eye; the scores are shown for reference
                    # only and should not be trusted for ranking tuning points.
                    cfg["sweep"] = False; sweep["busy"] = False; sweep["done"] = True
                cyc += 1
                t0 = time.time()
                b.cmd("BANDWIDTH 0"); b.cmd(f"FREQ {a.lock_lo}")
                # FULL LOCK EVERY CYCLE. Measured, not assumed: carrying the clock and
                # re-anchoring from 26 bursts gives match 0.161, from 78 bursts 0.173, with
                # the anchor swinging +-1000 px -- versus 0.57 and stable framing when each
                # cycle locks fresh. A fresh lock also runs engine.refine(), which sharpens
                # the clock against CURRENT data; a carried clock has drifted, and with a
                # slightly wrong clock the phase anchor never settles. Costs ~6 s of a 13 s
                # cycle and is worth it: a fast wrong frame is useless.
                e = E.Engine(32, tau=1e9); e.hop = 8
                last = 0
                while e.pc is None:
                    last = feed(b, e, 80)
                pc_s = e.pc
                anchor = float(e.info.get("offset") or 0.0)
                inc, ref, ph, pc = params(e, last)
                tr = time.time() - t0
                lo_now, bw_now = int(cfg["lo"]), int(cfg["bw"])
                b.cmd(f"BANDWIDTH {bw_now}"); b.cmd(f"FREQ {lo_now}")
                b.cmd("RESETFOLD4")
                per = 120
                for _ in range(max(1, a.bursts // per)):
                    b.cmd(f"FOLD4 {NY} {NX} {VT} {inc} {ref} {ph} 0 {per}")
                tf = time.time() - t0 - tr
                # quantised ship: 8-bit cells + per-(half,bin) scale, counts as uint16.
                # Bit-identical reconstruction to uint64, ~4.5x less data over USB.
                b.s.write(b"SHIPFOLD8\n"); head = b.s.readline().decode().split()
                if head[0] != "FOLD8DATA": raise RuntimeError(f"ship: {head}")
                ny, nx, nb = int(head[1]), int(head[2]), int(head[3]); nc = ny * nx
                scale = np.array([float(v) for v in head[5:13]], float).reshape(2, nb)
                raw = read_exact(b.s, 2 * nc * nb + 2 * nc * 2)
                ts = time.time() - t0 - tf - tr
                q = np.frombuffer(raw[:2*nc*nb], np.uint8).reshape(2, nc, nb).transpose(0, 2, 1).astype(np.float64)
                sums = q * (scale[:, :, None] / 255.0)
                cnts = np.frombuffer(raw[2*nc*nb:], np.uint16).reshape(2, nc).astype(np.float64)
                # ---- CROSS-CYCLE ACCUMULATION ----------------------------------------
                # Now that framing is stable, consecutive folds land in the same place and
                # can be averaged: noise falls as 1/sqrt(N) while the picture adds coherently.
                # Accumulate the GRID (pre-denoise), not finished images. Exponential, so a
                # changed screen fades in over ~N cycles instead of being averaged forever.
                # TEMPORAL MEDIAN of the framing. A single fold is too noisy to frame from:
                # per-cycle estimates swung 61 rows / 58 columns on pat_demo, and match
                # tracked them exactly (0.55 when vroll landed right, 0.08 when it did not).
                # Framing changes slowly, so estimate it across cycles and reject outliers.
                # CALIBRATED AGAINST GROUND TRUTH, not against the detector's own opinion.
                # Measured the true roll on all four pages by cross-correlating the un-rolled
                # fold against the known screen laid into a full HTxVT frame:
                #   TRUE vroll ~= 0   (7 of 12 reads within +-2 rows, every page)
                #   TRUE hroll ~= -13 (median; -8..-27)
                # while the image detectors reported -29..+39 and -30..+30. They were adding
                # far more error than they removed. The PHASE already frames both axes --
                # frame_origin() was right all along and every "fix" layered on top made it
                # worse. Trust it, and apply only the small measured column offset.
                vr_use = 0
                hr_use = a.hoff % nx
                Gc = roll_grid(sums, cnts, ny, nx, nb, vr_use, hr_use)
                nacc = max(1, int(cfg.get("acc", 1)))
                if acc is None or acc.shape != Gc.shape or nacc == 1:
                    acc, acc_n = Gc.copy(), 1
                else:
                    # +-6 px was far too narrow: the per-fold blanking detectors jitter by
                    # more than that, so folds were averaged misregistered and sim read 0.041
                    # between consecutive folds of the SAME screen.
                    dy, dx, _ = align_to(Gc.mean((0, 1)), acc.mean((0, 1)), lim=45)
                    # Similarity on the CENTRE only. The frame edges carry smeared blanking
                    # residue, which is identical whatever is on screen; including it kept a
                    # changed page scoring "same" and the accumulator showed stale content.
                    ca = centre_of(np.roll(np.roll(Gc, dy, 2), dx, 3).mean((0, 1)))
                    cb = centre_of(acc.mean((0, 1)))
                    ca = ca - ca.mean(); cb = cb - cb.mean()
                    sim = float((ca * cb).sum() / (np.sqrt((ca**2).sum() * (cb**2).sum()) + 1e-12))
                    # DEBOUNCE. Two single folds of the SAME screen correlate only ~0.3-0.5
                    # because each is noisy, so a bare threshold fired every cycle, reset the
                    # accumulator every time, and reliability never rose above min_rel:
                    # measured 98 of 115 cycles rejected and the viewer served one frozen
                    # frame for every page. Require two consecutive misses to call it a
                    # change; one noisy fold is not a new screen.
                    if sim < a.change_sim:
                        low += 1
                    else:
                        low = 0
                    if low >= 2:
                        acc, acc_n, low = Gc.copy(), 1, 0
                    else:
                        Gs = np.roll(np.roll(Gc, dy, 2), dx, 3)
                        k = 1.0 - 1.0 / nacc
                        acc = k * acc + (1.0 - k) * Gs
                        acc_n = min(acc_n + 1, nacc)
                img, rel, nbin = denoise(acc)
                m = None
                if truth is not None and truth.shape == img.shape:
                    A = img - img.mean(); B = truth - truth.mean()
                    cc = np.fft.irfft2(np.fft.rfft2(A) * np.conj(np.fft.rfft2(B)), A.shape)
                    cc /= (np.sqrt((A**2).sum() * (B**2).sum()) + 1e-12)
                    mk = np.zeros_like(cc, bool); mk[:12,:12]=mk[:12,-12:]=mk[-12:,:12]=mk[-12:,-12:]=True
                    m = round(float(np.abs(np.where(mk, cc, 0)).max()), 3)
                if rel < a.min_rel:          # bad lock: keep the previous good frame
                    now["info"] = dict(now.get("info", {}), state="ok", cycle=cyc,
                                       rejected=now.get("info", {}).get("rejected", 0) + 1,
                                       last_rel=round(rel, 3), cur_rel=round(rel, 3),
                                       cur_sim=round(float(sim), 3), cur_acc=acc_n)
                    continue
                lo_, hi_ = np.percentile(img, (1, 99))
                u = (np.clip((img - lo_) / (hi_ - lo_ + 1e-9), 0, 1) * 255).astype(np.uint8)
                buf = io.BytesIO(); Image.fromarray(u).resize((1152, 648), Image.LANCZOS).save(buf, "PNG", compress_level=1)
                now["png"] = buf.getvalue(); now["id"] += 1
                now["info"] = {"state": "ok", "lo": lo_now, "bw": bw_now, "bursts": a.bursts, "clock": round(pc/1e6, 6),
                               "ref_s": round(tr, 1), "fold_s": round(tf, 1), "ship_s": round(ts, 1),
                               "cycle_s": round(time.time() - t0, 1), "reliability": round(rel, 3),
                               "bins": nbin, "match": m, "id": now["id"], "cycle": cyc, "sweep": sweep["rows"],
                               "anchor_px": round(anchor, 1), "pc": round(pc_s, 1), "acc": acc_n, "acc_max": nacc, "vroll": LAST_ROLL["v"], "hroll": LAST_ROLL["h"], "sim": round(float(sim), 3),
                               "rejected": now.get("info", {}).get("rejected", 0)}
        except BaseException as ex:
            now["info"] = {"state": f"error: {ex}"}; time.sleep(3)


PAGE = """<!doctype html><meta charset=utf-8><title>HDMI leakage, on-chip fold</title>
<style>body{margin:0;background:#111;color:#ddd;font:15px system-ui;display:flex;flex-direction:column;align-items:center;gap:12px;padding:16px}
img{width:min(96vw,1152px);aspect-ratio:16/9;background:#000;border-radius:6px}.i{filter:invert(1)}
#s{color:#9a9;font-variant-numeric:tabular-nums}button{font:inherit;background:#222;color:#ddd;border:1px solid #444;border-radius:6px;padding:6px 12px}
#b{width:min(96vw,1152px);height:6px;background:#222;border-radius:3px;overflow:hidden}#bi{height:6px;width:0;background:#6cf}
#sw{display:flex;flex-wrap:wrap;gap:6px;width:min(96vw,1152px);justify-content:center}
.t{border:2px solid #333;border-radius:4px;cursor:pointer;position:relative}.t.sel{border-color:#6cf}
.t img{display:block;width:150px;height:84px;background:#000}.t span{display:block;font:11px system-ui;color:#aaa;text-align:center;padding:2px}</style>
<img id=p alt="Rebuilt screen"><div id=b><div id=bi></div></div>
<div>
<label>tuning point <select id=lo>
<option value=1930>1930 (13th)</option><option value=2005>2005 (13/14 mid)</option>
<option value=2079>2079 (14th)</option><option value=2153>2153 (14/15 mid)</option>
<option value=2227>2227 (15th)</option><option value=2302>2302 (15/16 mid)</option>
<option value=2376>2376 (16th)</option><option value=2450>2450 (16/17 mid)</option>
<option value=2524>2524 (17th)</option><option value=2599>2599 (17/18 mid)</option>
<option value=2673>2673 (18th)</option></select></label>
<label>filter <select id=bw>
<option value=0>widest (69 MHz)</option><option value=40>40</option>
<option value=25>25</option><option value=16>16</option><option value=13>13</option>
</select></label>
<button id=n>Invert</button><button id=rs>re-sweep</button></div><div id=s>starting</div><div id=sw></div>
<script>let id=-1,t0=Date.now(),last=20;const $=x=>document.getElementById(x);
$('n').onclick=()=>$('p').classList.toggle('i');
let synced=false;
$('lo').onchange=e=>fetch('/set?lo='+e.target.value);
$('bw').onchange=e=>fetch('/set?bw='+e.target.value);
$('rs').onclick=()=>{$('sw').innerHTML='';fetch('/resweep')};
let drawn='';
function gallery(rows,curLo,curBw){if(!rows||!rows.length){return}
 const key=rows.map(r=>r.lo+'_'+r.bw+':'+r.rel).join(',')+'|'+curLo+'|'+curBw;
 if(key===drawn)return;drawn=key;
 const bws=[...new Set(rows.map(r=>r.bw))];
 const los=[...new Set(rows.map(r=>r.lo))];
 let h='<table style="border-collapse:collapse"><tr><th></th>';
 bws.forEach(b=>h+=`<th style="font:12px system-ui;color:#aaa">BW ${b?b:'wide'}</th>`);
 h+='</tr>';
 los.forEach(lo=>{h+=`<tr><td style="font:12px system-ui;color:#aaa;padding-right:6px">${lo}</td>`;
  bws.forEach(bw=>{const r=rows.find(x=>x.lo==lo&&x.bw==bw);
   if(!r){h+='<td></td>';return}
   const sel=(lo==curLo&&bw==curBw)?' sel':'';
   h+=`<td><div class="t${sel}" data-lo="${lo}" data-bw="${bw}">`+
      `<img src="/thumb/${lo}_${bw}?${r.rel}"><span>${r.rel.toFixed(2)}</span></div></td>`});
  h+='</tr>'});
 h+='</table>';
 $('sw').innerHTML=h;
 $('sw').querySelectorAll('.t').forEach(d=>d.onclick=()=>{
   fetch(`/set?lo=${d.dataset.lo}&bw=${d.dataset.bw}`);drawn=''});}
setInterval(()=>{const f=Math.min(1,(Date.now()-t0)/1000/last);$('bi').style.width=(f*100)+'%'},100);
async function go(){try{const i=await(await fetch('/info')).json();
$('s').textContent=i.state+(i.cycle?` | cycle ${i.cycle} | LO ${i.lo} BW ${i.bw==0?'wide':i.bw} | ${i.bursts} bursts | ref ${i.ref_s}s + fold ${i.fold_s}s + ship ${i.ship_s}s = ${i.cycle_s}s | consistency ${Math.round(100*(i.reliability||0))}% | bins ${i.bins}` + (i.rejected?` | ${i.rejected} rejected`:'') + ``+(i.match!=null?` | match ${i.match}`:''):'');
if(!synced&&i.lo){synced=true;$('lo').value=String(i.lo);$('bw').value=String(i.bw);}
gallery(i.sweep,i.lo,i.bw);
if(i.id&&i.id!=id){id=i.id;$('p').src='/img.png?'+id;if(i.cycle_s)last=i.cycle_s;t0=Date.now()}}catch(e){$('s').textContent='program stopped'}setTimeout(go,500)}go()</script>"""


class H(BaseHTTPRequestHandler):
    def log_message(self, *_): pass
    def do_GET(self):
        p = self.path.split("?")[0]
        if p == "/": kind, body = "text/html", PAGE.encode()
        elif p == "/info":
            def cl(o):
                if isinstance(o, dict): return {k: cl(v) for k, v in o.items()}
                if isinstance(o, float) and not np.isfinite(o): return None
                return o
            kind, body = "application/json", json.dumps(cl(now["info"]), allow_nan=False).encode()
        elif p == "/img.png": kind, body = "image/png", now["png"]
        elif p.startswith("/thumb/"):
            kind, body = "image/png", now["thumbs"].get(p.split("/")[-1], b"")
        elif p == "/resweep":
            cfg["sweep"] = True; kind, body = "text/plain", b"ok"
        elif p == "/set":
            q = self.path.split("?", 1)[1] if "?" in self.path else ""
            for kv in q.split("&"):
                k, _, v = kv.partition("=")
                try:
                    if k == "lo" and 1800 <= int(v) <= 2800: cfg["lo"] = int(v)
                    elif k == "bw" and (int(v) == 0 or 13 <= int(v) <= 69): cfg["bw"] = int(v)
                except ValueError: pass
            kind, body = "text/plain", b"ok"
        else: self.send_error(404); return
        self.send_response(200); self.send_header("Content-Type", kind)
        self.send_header("Cache-Control", "no-store"); self.send_header("Content-Length", str(len(body)))
        self.end_headers(); self.wfile.write(body)


threading.Thread(target=worker, daemon=True).start()
print(f"open http://127.0.0.1:{a.http}", flush=True)
ThreadingHTTPServer(("127.0.0.1", a.http), H).serve_forever()
