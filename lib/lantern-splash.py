#!/usr/bin/env python3
"""Render Lantern's splash for the Linux framebuffer (/dev/fb0).

It covers the moments between the launcher closing and Moonlight's picture
(and back), which would otherwise show a black console. The image is drawn
once at low resolution with dithering, scaled up, and cached as raw pixels in
the framebuffer's own format, so showing it is just `cat file > /dev/fb0`.

usage: lantern-splash.py OUTPUT_FILE   (reads geometry from /sys/class/graphics/fb0)
"""

import math
import sys
from pathlib import Path

FB = Path("/sys/class/graphics/fb0")
INK = (12, 10, 15)
AMBER = (245, 183, 92)
EMBER = (226, 109, 61)
BAYER = ((0, 8, 2, 10), (12, 4, 14, 6), (3, 11, 1, 9), (15, 7, 13, 5))


def geometry():
    w, h = (int(v) for v in (FB / "virtual_size").read_text().strip().split(","))
    bpp = int((FB / "bits_per_pixel").read_text().strip())
    stride = int((FB / "stride").read_text().strip())
    return w, h, bpp, stride


def pixel(x, y, lw, lh):
    """Colour at a low-res pixel: a soft glow with a small flame above centre."""
    cx, cy = lw / 2, lh * 0.46
    dx, dy = (x - cx) / lw, (y - cy) / lh
    glow = math.exp(-((dx / 0.30) ** 2 + (dy / 0.42) ** 2)) * 0.20
    ember = math.exp(-((dx / 0.18) ** 2 + (dy / 0.26) ** 2)) * 0.08
    # The flame: a teardrop, brighter at the bottom.
    fx, fy = (x - cx) / (lw * 0.010), (y - cy) / (lh * 0.026)
    flame = 0.0
    if fy > -1.0:
        r = fx * fx + (fy * (0.75 if fy < 0 else 1.0)) ** 2
        if r < 1.0:
            flame = 1.0 - r * 0.35
    halo = math.exp(-((dx / 0.035) ** 2 + (dy / 0.06) ** 2)) * 0.35
    out = []
    for i in range(3):
        v = INK[i] + AMBER[i] * (glow + halo) + EMBER[i] * ember
        v = v * (1 - flame) + AMBER[i] * flame
        out.append(min(255.0, v))
    return out


def render(path):
    w, h, bpp, stride = geometry()
    scale = 4 if w >= 2560 else 2
    lw, lh = math.ceil(w / scale), math.ceil(h / scale)
    rows = []
    for y in range(lh):
        row = bytearray()
        for x in range(lw):
            r, g, b = pixel(x, y, lw, lh)
            if bpp == 16:
                t = (BAYER[y & 3][x & 3] + 0.5) / 16  # dither away 16-bit banding
                R = min(31, int(r / 255 * 31 + t))
                G = min(63, int(g / 255 * 63 + t))
                B = min(31, int(b / 255 * 31 + t))
                v = (R << 11) | (G << 5) | B
                px = bytes((v & 0xFF, v >> 8))
            else:
                px = bytes((int(b), int(g), int(r), 255))
            row += px * scale
        line = bytes(row[: w * (bpp // 8)]).ljust(stride, b"\0")
        rows.append(line)
    out = bytearray()
    for line in rows:
        for _ in range(scale):
            out += line
    out = bytes(out[: stride * h])
    tmp = Path(str(path) + ".tmp")
    tmp.parent.mkdir(parents=True, exist_ok=True)
    tmp.write_bytes(out)
    tmp.replace(path)


if __name__ == "__main__":
    render(sys.argv[1])
