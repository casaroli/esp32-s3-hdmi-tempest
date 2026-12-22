# HDMI TEMPEST with an ESP32-S3

Reconstruct the picture on an HDMI monitor from the **unintentional radio
leakage of its cable** - received with nothing but an **ESP32-S3 dev board**.

No SDR dongle, no special RF front-end. The ESP32-S3's Wi-Fi radio is put into
an undocumented raw-I/Q capture mode and used as a crude software-defined radio
tuned near 1.9–2.7 GHz, where harmonics of the HDMI pixel clock leak out of the
cable and connector. The chip locks onto the monitor's pixel clock, then folds
every captured sample into a screen-sized grid **on the ESP32-S3 itself**
(`live_fold.py`) - a 4-point DFT per pixel, accumulated in PSRAM - and ships
back a finished frame roughly every 11 s. An older host-side path (`engine.py`)
streams raw I/Q over USB instead and takes about two minutes per frame.

This is a classic **TEMPEST** / Van Eck side channel, reproduced on a commodity
ESP32-S3 dev board.

> ⚠️ **For authorized security research and education only** - on your own
> equipment or with explicit permission. See [Scope](#scope--ethics).

### Hardware you need

| | requirement | why |
|---|---|---|
| Board | **ESP32-S3 with PSRAM** | the on-chip fold lives in PSRAM |
| PSRAM | **8 MB is enough** (verified on hardware; 16 MB also works) | the fold allocates **5.33 MB**: 4.26 MB of accumulators (2 halves x 4 DFT bins x uint32) + 1.07 MB of counts, on the default 225x592 grid. Tested on an 8 MB octal-PSRAM ESP32-S3: allocation succeeds and the picture comes through at ~11 s per frame |
| PSRAM mode | **octal** | the shipped build is `CONFIG_SPIRAM_MODE_OCT` at 80 MHz |
| Flash | the shipped build targets **32 MB octal flash** (what both test boards have; flashed `--flash-mode dout --flash-freq 80m --flash-size 32MB`) | the app image is 0.71 MB and the partition table reserves a 1 MB app slot, but the bootloader is built for this board's 32 MB octal flash, so a smaller or quad-SPI part is untested |

A board with **2 MB PSRAM will not run the on-chip fold** - shrink the grid
(`NY`/`NX` at the top of `live_fold.py`) or use the slower host-side `engine.py` path, which streams raw
I/Q over USB and needs no PSRAM at all.

![The setup](samples/00-setup.jpg)

*Left: the laptop, rebuilding the screen from radio alone - all five lines of
the readability ladder, down to "this line is too small". Right: the actual
monitor, showing the real thing. Centre: the ESP32-S3 dev board, coupled to the
HDMI cable by proximity and connected to the laptop only by USB - its radio is
the entire receiver. The status line reads the live numbers: LO 2599 MHz,
BW 40 MHz, 600 bursts, ref 4.9 s + fold 2.3 s + ship 3.7 s = 10.9 s per frame.*

---

## What it can and can't read

The receiver's usable bandwidth (~40–69 MHz) limits horizontal resolution, so
you recover **large text, headings, layout and images - not body text.** That is
the coarse-text regime typical of a narrowband receiver like this one; wideband
SDR setups in the literature resolve more.

Which harmonic works best **drifts** - a tuning point that is the strongest one
hour can be dead the next, as the cable, the room and the board warm and move.
The viewer sweeps LO x filter-bandwidth on startup for this reason; re-sweep
whenever the picture degrades everywhere at once.

### Big text is readable

A deliberately-sized "readability ladder" on the monitor, rebuilt over the air:

![Readable text](samples/01-text-readable.png)

"TEMPEST" and "ESP32-S3" are crisp, and the 50 px and 30 px lines below them
are still legible - readable caps go down to roughly 30–50 screen px. The last
line is at the edge of what the bandwidth allows.

### Web pages: layout and images, not paragraphs

Wikipedia's ESP32 article - the two-column layout lines up, and the two images
on the page (the infobox photo, upper right, and the die-shot, lower left) show
up as distinct dark blocks in roughly the right places; the body text is below
the readable limit:

![Wikipedia ESP32](samples/02-wikipedia-esp32.png)

The official **espressif.com ESP32-S3 product page** - recovered by an ESP32-S3.
It separates into horizontal bands - the bright hero banner, the nav bar, the
text blocks below - but no single element is legible: structure survives, content
does not:

![espressif.com ESP32-S3](samples/03-espressif-esp32s3.png)

---

## Requirement: the HDMI source must be **unencrypted (no HDCP)**

This attack reads the **analog radio leakage of the TMDS data** on the cable. It
works **only when that data is sent in the clear.**

- If the link is protected with **HDCP** (High-bandwidth Digital Content
  Protection), the TMDS data is **encrypted** before it ever reaches the cable.
  The leakage then carries only scrambled, noise-like bits - **no image can be
  reconstructed.** (We do **not** attempt to break or circumvent HDCP, and this
  project cannot.)
- Ordinary desktop content - a **web browser, a document, a terminal, a
  slideshow** - is normally sent **unencrypted**. HDCP typically engages only for
  protected media playback (e.g. Netflix, Blu-ray, some DRM'd apps/outputs).
- Some devices force HDCP on for certain outputs or content and will **not** work
  as a source. On a Mac tested here, the external display showed an active HDCP
  session as soon as the monitor connected and would not work as a source; whether
  every Mac does this was not established.

**Test rig here:** a Linux laptop driving the monitor with
`Content Protection = off` (unencrypted DP→HDMI). That is the one hard
requirement: **an HDMI/DP source outputting an unencrypted signal.**

---

## How it works

1. **Leakage.** HDMI serializes each colour channel as a ~1.485 Gbit/s (@1080p60)
   TMDS bitstream - 10 bits per pixel - clocked by the ~148.5 MHz pixel clock.
   The cable and connector radiate harmonics of that clock; the image rides on
   them as amplitude modulation. Harmonics 13-18 fall between **1.93 and
   2.67 GHz**, inside the ESP32-S3 Wi-Fi tuning range.

   The best tuning point measured here is **2599 MHz with a ~40 MHz filter**,
   and it is *not* on a harmonic: the 17th (2524.5) and 18th (2673) are both
   about 74 MHz away, outside the +-20 MHz passband. Why that point wins is not
   established - treat tuning as **empirical**, sweep it, and pick by eye.
2. **Capture, in bursts - not a stream.** The ESP32-S3 Wi-Fi radio is switched
   into a raw-I/Q debug mode (ESP-SDR). The ADC runs at up to **80 MS/s**, but
   that is the rate *inside a burst*: each `CAP16` grabs 16380 signed 8-bit I/Q
   samples into the chip's RAM - about **205 us** of signal - and the host then
   reads them back. Nothing streams at 80 MS/s, and the link could not carry it:
   80 MS/s of 8-bit I+Q is 160 MB/s, against a measured ~440 KB/s over this USB
   link. The real duty cycle over USB is around **0.4%**; the on-chip fold does
   better precisely because it never ships the raw bursts (see step 4).

   That burstiness is why the fold exists. No single snapshot sees more than a
   fraction of a line, so thousands of short captures are tagged with their
   position in the frame and accumulated into one picture.
3. **Fold, on the chip (`live_fold.py` + firmware).** The host locks the
   monitor's exact pixel clock at a strong harmonic, then hands the chip a phase
   reference. The ESP32-S3 runs a 4-point DFT per pixel - the twiddle factors
   are only +-1 and +-j, so it costs additions and negations, no multiplies -
   squares each bin and accumulates it into a **225x592** grid in PSRAM, keyed
   by HDMI frame phase. Samples are split into two independent halves, which is
   what makes the denoiser possible. Folding 600 bursts takes ~2.3 s.
4. **Transmission over USB.** The finished grid is read back over the same
   USB serial link, and its size is what makes the whole approach practical.
   Raw, the accumulators and counts are **5.33 MB** (uint32), which at the
   measured ~440 KB/s would take about 12 s per frame. The chip instead quantises
   each (half, bin) plane to 8 bits with its own scale factor and sends
   **1.60 MB**, about **3.6 s** - with no measurable loss: the reconstruction
   scores the same as shipping the full uint32 accumulators. This transfer, not
   the folding, is the largest slice of the ~11 s frame time.
5. **Denoise, on the host.** An SVD across the DFT bins keeps the component the
   two halves agree on - the picture - and discards what they do not - noise.
   Bins that disagree between halves are dropped before the decomposition.

Framing is **not** detected from the picture: the clock phase already fixes both
axes, and only a fixed -13 column offset is applied. Image-based blanking
detectors were tried and dropped from the live path, which now applies only that
fixed offset; calibration against known screens showed they added more error than
they removed. They remain in the code and still frame the startup sweep
thumbnails, which is one reason those are picked by eye rather than by score.

Timing for 1080p60: HTotal 2200 x VTotal 1125, line rate 67.5 kHz, frame 60 Hz,
pixel clock ~148.5 MHz. Capture at 80 MS/s with the analog filter at 40 MHz.

---

## Limits

Every number below is measured on this rig, not estimated.

**Capture is in short bursts.** A burst is 16380 samples, about **205 us** of
video. Over USB a burst costs roughly **49 ms** of wall time once the round trip
is paid (~0.4% duty); during the on-chip fold, with no USB per burst, a burst
takes about **3.8 ms** (~5% duty). Everything between bursts is lost either way.
The fold exists to put thousands of those slivers back together, and it only
works because the picture repeats every frame.

**Bandwidth sets the horizontal resolution.** The analog filter runs 13-69 MHz
and there is no bypass. Pixel-clock harmonics are 148.5 MHz apart, so **only
one harmonic can ever be in the passband** - the others are filtered away and
cannot be combined. Against a 1920-pixel line, that is why readable text
bottoms out around **30-50 screen px** and body text never resolves.

**Folding: more integration stops helping, then hurts.** Correlation against a
known screen is best in the 600-1200 range and falls away well past it. Run-to-run
spread is about 0.055, so the 600/1200/2400 rows below are within noise of each
other; only 4800 is clearly worse:

| bursts | ~fold time | correlation vs truth |
|---|---|---|
| 600 | 2.3 s | 0.699 |
| 1200 | 4.6 s | 0.767 |
| 2400 | 9.2 s | 0.690 |
| 4800 | 18 s | 0.587 |

The monitor's clock drifts relative to the lock, so a longer fold smears what a
shorter one resolves: the per-block clock estimate wanders about **+-17 Hz**,
which is **~47 px of smear** across a 2.8 s fold. The split-half reliability
score stays near 0.92 through all of it and **cannot see this** - it measures
agreement, and a uniform smear agrees with itself.

**Transmission is the bottleneck, not the folding.** The grid is 5.33 MB raw;
8-bit quantisation cuts it to **1.60 MB**, which still takes **~3.6 s** at the
measured ~440 KB/s. Folding the same frame takes 2.3 s. Shrinking the grid is
the only lever that moves this.

**Delay: about 11 s per frame, and it is not video.**

| phase | time |
|---|---|
| lock the pixel clock | ~4.9 s |
| fold on the chip | ~2.3 s |
| ship over USB | ~3.7 s |
| **total** | **~10.9 s** |

The screen has to hold still for the whole fold. Anything that changes within
it - a cursor, a video, a scroll - averages into the background. This reads
static content: a document, a slide, a terminal, a page left open.

**The tuning point drifts.** A point that is strongest now can be dead hours
later as the cable, the board and the room move and warm. Measured here: LO
1930 was the best point one afternoon and ranked 23rd of 33 by that evening.
Re-sweep whenever the picture degrades everywhere at once.

---

## Running it

Hardware: an **ESP32-S3** dev board with the ESP-SDR raw-capture firmware
(`firmware/`), connected by its **native USB** port. An unencrypted HDMI source
driving a monitor, with the board's antenna near the cable/connector.

*The whole receiver is an ESP32-S3-WROOM-2 dev board, coupled to the HDMI cable
by proximity alone - no physical connection.*

![Antenna coupling, top view](samples/00-board.jpg)

![Antenna coupling, side view](samples/00-board2.jpg)

**Live view** - on-chip fold, a new frame about every 11 s:

```bash
uv run --with numpy --with pillow --with pyserial python live_fold.py --lo 2599 --bw 40
# then open http://127.0.0.1:8766
```

It sweeps LO x filter-bandwidth on startup and shows the results as a clickable
gallery; pick a point by eye. The sweep locks the clock fresh for each of its 33
points and takes a few minutes; pass `--no-sweep` to go straight to `--lo/--bw`.
**Do not rank tuning points by the reliability number** - it measures how much
the two halves agree, which a uniform smear also achieves.

The live view averages the last few folds together to cut noise (`--acc`,
default 6), so the image on screen is a running average, not a single fold, and a
changed screen takes a cycle or two to settle.

The older host-side path streams raw I/Q over USB and takes ~2 minutes a frame:

```bash
uv run --with numpy --with pillow --with pyserial python live.py --mode 80 --gain 80
# then open http://127.0.0.1:8765
```

**Key files**

| File | Purpose |
|------|---------|
| `live_fold.py` | **Main tool**: on-chip fold + live viewer on `127.0.0.1:8766` |
| `engine.py` | Clock lock + frame folding + SVD denoiser (the reconstruction) |
| `live.py` | Older host-side viewer on `127.0.0.1:8765` (raw I/Q over USB) |
| `fold_client.py` | Batch driver for the on-chip fold (saves grids to `.npz`) |
| `leak_test.py` | ESP32-S3 board interface (capture, tune, gain) |
| `record.py` | Record raw captures to disk for offline work |
| `show_linux.py` | Display a target image on the remote Linux source (test harness) |
| `pat_demo.png` | The readability-ladder test target |
| `firmware/` | Patched ESP-SDR firmware for the S3: one patch against upstream `3ab3b65`, the prebuilt app/bootloader/partition images, and the vendored upstream source (with `esp-dsp`) |

Best settings found here: **LO 2599 MHz, filter BW 40 MHz, 80 MS/s, 600 bursts
(~2.3 s) per fold**, giving a frame about every 11 s. Expect this to differ on
your rig, and to **drift over hours** - re-run the sweep when the picture
degrades everywhere at once. The serial port is auto-detected; override with
`$TEMPEST_PORT` or `--port`.

---

## License and credits

This project is **GPL-3.0**, see [LICENSE](LICENSE).

It must be: the firmware here is derived from **[ESP-SDR](https://github.com/ESPARGOS/esp-sdr)**
by ESPARGOS, which is GPL-3.0. `firmware/` contains patches against upstream
commit **`3ab3b65`** ("Fix capture clock stalls on C5 and C61") and a binary
built from those patched sources, so both are derivative works and carry the
same license. The host-side Python is licensed GPL-3.0 as well, to keep one
license across the repo.

**Corresponding source for the shipped binary** (`firmware/esp_sdr_tempest_s3.bin`):

```bash
git clone https://github.com/ESPARGOS/esp-sdr.git && cd esp-sdr
git checkout 3ab3b65
git submodule update --init components/esp-dsp   # pinned at a53a075
git apply <this-repo>/firmware/esp-sdr-3ab3b65-tempest.patch
idf.py -DIDF_TARGET=esp32s3 \
  -DSDKCONFIG_DEFAULTS="sdkconfig.defaults;sdkconfig.defaults.esp32s3" \
  build            # ESP-IDF v6.1.1; the app is build/esp_sdr.bin
```

The patch already turns on octal PSRAM and 32 MB octal flash in
`sdkconfig.defaults.esp32s3`, and the PSRAM size is auto-detected at boot, so this
one build runs on both the 8 MB and 16 MB boards - there is no separate 16 MB
build.

(Verified: this recipe applies the patch cleanly and builds, and the shipped
`firmware/*.bin` are its output - built here from the vendored tarball below. A
rebuild of your own differs only in the embedded build timestamp, so it will not
be byte-for-byte identical, but is otherwise the same firmware.)

If upstream ever moves or disappears, `firmware/esp-sdr-3ab3b65.tar.gz` is that
exact commit - **including the `esp-dsp` submodule content** (commit `a53a075`),
so it builds with no further downloads - vendored so the corresponding source for
the shipped binary stays available independently of anyone else's server:

```bash
mkdir -p /tmp/esp-sdr && tar xzf firmware/esp-sdr-3ab3b65.tar.gz -C /tmp/esp-sdr && cd /tmp/esp-sdr
git apply <this-repo>/firmware/esp-sdr-3ab3b65-tempest.patch
# then the same idf.py build as above
```

```
esp-sdr-3ab3b65.tar.gz                  sha256 bd9130b74265cc3e9787088066e747b09781c4c8f416d3c1b49f03b8b3e3e6d1
esp_sdr_tempest_s3.bin                  sha256 9e1b35d405a1be56533d6275cc1f2af3780ca2be5ecce86bca6a80d09f53da2f
esp_sdr_tempest_s3.bootloader.bin       sha256 e8e6e7e1eb66d42dd04be13448d77dbc0a78c0320e4eef720a067edee9ba63cd
esp_sdr_tempest_s3.partition-table.bin  sha256 7f00b6c042a89b15b0cac534f82ed988caf29278ff5700b0c511eb1b5bb7c820
```

**Flashing the prebuilt binary.** A blank board needs all three images - bootloader,
partition table and app. They are built from exactly the sources above:

```bash
uv run --with esptool python -m esptool --chip esp32s3 --baud 921600 \
  write-flash --flash-mode dout --flash-freq 80m --flash-size 32MB \
  0x0      firmware/esp_sdr_tempest_s3.bootloader.bin \
  0x8000   firmware/esp_sdr_tempest_s3.partition-table.bin \
  0x10000  firmware/esp_sdr_tempest_s3.bin
```

(Re-flashing only the app later can write `0x10000 firmware/esp_sdr_tempest_s3.bin`
on its own. If an esptool reset drops the board into the ROM loader so it stops
answering, add `--after watchdog-reset`.)

The ESP32-S3 raw-I/Q capture mode, and the firmware that exposes it, are
ESPARGOS' work - this project only adds the on-chip folding and the host-side
reconstruction. The ESP-IDF components under `platform/` are Espressif's,
Apache-2.0.

---

## Scope & ethics

This demonstrates a well-documented emanation side channel to understand and
defend against it. Use it only on **equipment you own or are authorized to
test.** It does **not** break HDCP or any encryption - it only reads signals
already sent in the clear, and it cannot recover protected (HDCP) content.
Reconstruction is limited to coarse text and layout.
