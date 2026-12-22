# SPDX-License-Identifier: GPL-3.0-only
"""Live view of an HDMI screen from its radio leakage. Only reachable from this computer.

  uv run --with numpy --with pillow --with pyserial python live.py [--mode 80|40] [--http 8765]

Then open http://127.0.0.1:8765
"""
import argparse, io, json, queue, threading, time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import numpy as np
from PIL import Image
import engine as E, leak_test as L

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


ap = argparse.ArgumentParser()
ap.add_argument("--port", default=default_port()); ap.add_argument("--mode", type=int, default=80, choices=(80, 40))
ap.add_argument("--http", type=int, default=8765); ap.add_argument("--gain", type=int, default=72)
ap.add_argument("--replay", nargs=2, metavar=("FILE", "SET"), help="play back a record.py file instead of using the board")
a = ap.parse_args()
E.FS, E.LO, WIN, RATE, BW = (80e6, 2227e6, 64, 0, 0) if a.mode == 80 else (40e6, 2242e6, 32, 1, 40)

blocks = queue.Queue(maxsize=3)
now = {"grey": b"", "colour": b"", "info": {"state": "starting"}, "id": 0}
ctl = {"tau": 15.0, "reset": False, "smooth": 1.0}


def png(arr):
    b = io.BytesIO(); Image.fromarray(arr).resize((1152, 648), Image.BICUBIC).save(b, "PNG", compress_level=1); return b.getvalue()


def replay():
    z = np.load(a.replay[0]); x = z[a.replay[1]]; t = [(int(c) // 240, int(c) % 2 ** 32) for c in z[a.replay[1] + "_cyc"]]
    for i in range(0, len(x), 24): blocks.put((i == 0, list(x[i:i + 24]), t[i:i + 24])); time.sleep(.3)


def capture():
    while True:
        try:
            b = L.Board(a.port); b.cmd(f"FREQ {int(E.LO / 1e6)}"); b.cmd(f"BANDWIDTH {BW}"); b.cmd(f"GAIN MANUAL {a.gain}"); b.capture(rate=RATE)
            fresh = True
            while True:
                X, T, t0 = [], [], time.time()
                while time.time() - t0 < 1.0:
                    x = b.capture(rate=RATE)
                    if x is not None: X.append(np.stack([x.real, x.imag], -1).astype(np.int8)); T.append(b.t)
                if len(X) < 5: raise RuntimeError("too few recordings")
                try: blocks.put_nowait((fresh, X, T)); fresh = False
                except queue.Full: pass
        except BaseException as e:
            now["info"] = {"state": f"board problem: {e}"}; time.sleep(3)


def process():
    e = E.Engine(WIN, ctl["tau"]); lost = 0; searching = "locking onto the monitor's clock"
    while True:
        fresh, X, T = blocks.get(); t0 = time.time()
        if fresh or ctl["reset"]: e.reset(); ctl["reset"] = False; lost = 0
        e.tau = ctl["tau"]
        try:
            e.add(X, T); i = e.info
            if e.pc is not None:
                # no steady gap between lines means no HDMI signal, or a wrong lock: start again
                if i.get("steady", 9) < .6: searching = "no HDMI signal found, still looking"; now["info"] = {"state": searching}; e.reset(); continue
                searching = "signal lost, looking again"
                lost = lost + 1 if i.get("gap", 9) < 2 else 0
                if lost >= 5: now["info"] = {"state": searching}; e.reset(); lost = 0; continue
                p = e.picture(ctl["smooth"], ctl["smooth"])
                if p: now["grey"], now["colour"] = png(p[0]), png(p[1]); now["id"] += 1
            else: now["info"] = {"state": searching}; continue
            now["info"] = {k: (float(v) if isinstance(v, np.floating) else v) for k, v in e.info.items()} | {"recordings": e.seen, "replay": bool(a.replay), "busy_ms": int(1000 * (time.time() - t0)), "id": now["id"]}
        except Exception as x:
            now["info"] = {"state": f"processing error: {x!r}"}; e.reset()


PAGE = """<!doctype html><meta charset=utf-8><title>HDMI leakage, live</title>
<style>body{margin:0;background:#111;color:#ddd;font:15px system-ui;display:flex;flex-direction:column;align-items:center;gap:12px;padding:16px}
img{width:min(96vw,1152px);aspect-ratio:16/9;background:#000;border-radius:6px}.i{filter:invert(1)}
div{display:flex;gap:16px;flex-wrap:wrap;align-items:center}button,select{font:inherit;background:#222;color:#ddd;border:1px solid #444;border-radius:6px;padding:6px 12px}#s{color:#9a9;font-variant-numeric:tabular-nums}</style>
<img id=p alt="Rebuilt screen"><div>
<label>Memory <select id=t><option value=5>5 s (fast, noisy)<option value=15 selected>15 s<option value=40>40 s<option value=120>2 min (slow, clean)</select></label>
<label>Smoothing <select id=m><option value=0.6>low<option value=1 selected>medium<option value=1.8>high</select></label>
<button id=c>Colour</button><button id=n>Invert</button><button id=r>Start again</button></div><div id=s>starting</div>
<script>let k='grey',id=-1;const $=x=>document.getElementById(x),set=q=>fetch('/set?'+q);
$('c').onclick=()=>{k=k=='grey'?'colour':'grey';$('c').textContent=k=='grey'?'Colour':'Grey';id=-1};$('n').onclick=()=>$('p').classList.toggle('i');
$('r').onclick=()=>set('reset=1');$('t').onchange=e=>set('tau='+e.target.value);$('m').onchange=e=>set('smooth='+e.target.value);
async function go(){try{const i=await(await fetch('/info')).json();
$('s').textContent=(i.replay?'REPLAY of a recording | ':'')+i.state+(i.clock?` | pixel clock ${i.clock.toFixed(5)} MHz | signal ${i.gap} | picture quality ${Math.round(100*(i.reliability||0))} % | ${i.recordings||0} recordings`:'');
if(i.id&&i.id!=id){id=i.id;$('p').src='/'+k+'.png?'+id}}catch(e){$('s').textContent='program stopped'}setTimeout(go,500)}go()</script>"""


class H(BaseHTTPRequestHandler):
    def log_message(self, *_): pass

    def do_GET(self):
        path, _, q = self.path.partition("?"); kind, body = "text/html", b""
        if path == "/": body = PAGE.encode()
        elif path == "/info": kind, body = "application/json", json.dumps(now["info"]).encode()
        elif path in ("/grey.png", "/colour.png"): kind, body = "image/png", now[path[1:-4]]
        elif path == "/set":
            k, _, v = q.partition("=")
            try:
                if k == "reset": ctl["reset"] = True
                elif k in ("tau", "smooth"): ctl[k] = min(max(float(v), .3), 300)
            except ValueError: pass
        else: self.send_error(404); return
        self.send_response(200); self.send_header("Content-Type", kind); self.send_header("Cache-Control", "no-store"); self.send_header("Content-Length", str(len(body))); self.end_headers(); self.wfile.write(body)


for f in (replay if a.replay else capture, process): threading.Thread(target=f, daemon=True).start()
print(f"open http://127.0.0.1:{a.http}", flush=True)
ThreadingHTTPServer(("127.0.0.1", a.http), H).serve_forever()
