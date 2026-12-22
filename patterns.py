# SPDX-License-Identifier: GPL-3.0-only
"""Make exact 1920x1080 test pictures: uv run --with numpy --with pillow python patterns.py"""
import numpy as np
from PIL import Image, ImageDraw, ImageFont
W, H = 1920, 1080
def save(n, a): Image.fromarray(a.astype(np.uint8)).convert("RGB").save(f"pat_{n}.png")
x = np.arange(W)
save("black", np.zeros((H, W)))
save("stripes", np.tile((x // 2 % 2) * 255, (H, 1)))          # 2 pixels on, 2 off
save("bars", np.tile((x // 240 % 2) * 255, (H, 1)))
# random grey columns: every line identical, spectrum spread wide, best for the line detector
save("noisebars", np.tile(np.random.default_rng(1).integers(0, 2, W) * 255, (H, 1)))
im = Image.new("L", (W, H)); d = ImageDraw.Draw(im)
d.text((W / 2, H / 2), "S3", 255, font=ImageFont.truetype("/System/Library/Fonts/Helvetica.ttc", 800), anchor="mm")
im.convert("RGB").save("pat_text.png")
