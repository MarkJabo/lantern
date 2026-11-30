#!/usr/bin/env python3
"""Fill the Linux framebuffer (/dev/fb0) with Lantern's background colour.

It covers the moments between the launcher closing and Moonlight's picture
(and back), which would otherwise show a black console with a cursor or old
text. A plain fill, not a logo: the framebuffer is 16-bit and the launcher's
own artwork can't be drawn there at the TV's resolution without looking
pixelated. Cached as raw pixels in the framebuffer's own format, so showing it
is just `cat file > /dev/fb0`.

usage: lantern-splash.py OUTPUT_FILE   (reads geometry from /sys/class/graphics/fb0)
"""

import sys
from pathlib import Path

FB = Path("/sys/class/graphics/fb0")
INK = (12, 10, 15)  # the launcher's --ink


def geometry():
    w, h = (int(v) for v in (FB / "virtual_size").read_text().strip().split(","))
    bpp = int((FB / "bits_per_pixel").read_text().strip())
    stride = int((FB / "stride").read_text().strip())
    return w, h, bpp, stride


def pixel_bytes(rgb, bpp):
    r, g, b = rgb
    if bpp == 16:
        v = (round(r / 255 * 31) << 11) | (round(g / 255 * 63) << 5) | round(b / 255 * 31)
        return bytes((v & 0xFF, v >> 8))
    return bytes((b, g, r, 255))


def render(path):
    w, h, bpp, stride = geometry()
    line = (pixel_bytes(INK, bpp) * w)[:stride].ljust(stride, b"\0")
    tmp = Path(str(path) + ".tmp")
    tmp.parent.mkdir(parents=True, exist_ok=True)
    tmp.write_bytes(line * h)
    tmp.replace(path)


if __name__ == "__main__":
    render(sys.argv[1])
