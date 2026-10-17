#!/usr/bin/env python3
"""Renders the display screens to images, without the hardware.

A pixel-for-pixel Python port of the firmware's SDF renderer (same shapes,
sizes, colors and RGB565 blending), used to tweak the graphics and to build
the images in docs/. Keep the constants in sync with claude_status.ino.

    python3 tools/render_screens.py [output_dir]      # default: docs/

Requires Pillow and NumPy.
"""

import math
import os
import sys

import numpy as np
from PIL import Image, ImageDraw, ImageFont

S = 240
CX = CY = 120.0


def rgb565(r, g, b):
    return ((r & 0xF8) << 8) | ((g & 0xFC) << 3) | (b >> 3)


C_BLACK = rgb565(0x00, 0x00, 0x00)
C_WHITE = rgb565(0xFF, 0xFF, 0xFF)
C_ORANGE = rgb565(0xE6, 0x7A, 0x4A)
C_RED = rgb565(0xE0, 0x30, 0x36)
C_GREEN = rgb565(0x2B, 0xA8, 0x58)
C_CLOCK = rgb565(0xF2, 0xEC, 0xE4)
C_TRACK = rgb565(0x30, 0x2A, 0x26)


def blend565(bg, fg, a8):
    """Same integer trick as the firmware (5-bit alpha), emulating uint32 math."""
    m = 0xFFFFFFFF
    a = (a8 + 4) >> 3
    b = (bg | (bg << 16)) & 0x07E0F81F
    f = (fg | (fg << 16)) & 0x07E0F81F
    r = (b + ((((f - b) & m) * a & m) >> 5)) & m & 0x07E0F81F
    return (r | (r >> 16)) & 0xFFFF


def plot(fb, x, y, d, color):
    if d >= 0.5:
        return
    fb[y][x] = color if d <= -0.5 else blend565(fb[y][x], color, int((0.5 - d) * 255.0))


def draw_shape(fb, bx0, by0, bx1, by1, color, sdf):
    for y in range(max(math.floor(by0) - 1, 0), min(math.ceil(by1) + 1, S - 1) + 1):
        for x in range(max(math.floor(bx0) - 1, 0), min(math.ceil(bx1) + 1, S - 1) + 1):
            plot(fb, x, y, sdf(x + 0.5, y + 0.5), color)


def sd_circle(px, py, cx, cy, r):
    return math.hypot(px - cx, py - cy) - r


def sd_capsule(px, py, ax, ay, bx, by, r):
    pax, pay, bax, bay = px - ax, py - ay, bx - ax, by - ay
    len2 = bax * bax + bay * bay
    h = (pax * bax + pay * bay) / len2 if len2 > 0 else 0.0
    h = min(max(h, 0.0), 1.0)
    return math.hypot(pax - bax * h, pay - bay * h) - r


def sd_trapezoid(px, py, r1, r2, he):
    px = abs(px)
    cax = px - min(px, r1 if py < 0 else r2)
    cay = abs(py) - he
    k2x, k2y = r2 - r1, 2 * he
    t = ((r2 - px) * k2x + (he - py) * k2y) / (k2x * k2x + k2y * k2y)
    t = min(max(t, 0.0), 1.0)
    cbx = px - r2 + k2x * t
    cby = py - he + k2y * t
    s = -1.0 if (cbx < 0 and cay < 0) else 1.0
    return s * math.sqrt(min(cax * cax + cay * cay, cbx * cbx + cby * cby))


def disc(fb, cx, cy, r, c):
    draw_shape(fb, cx - r, cy - r, cx + r, cy + r, c, lambda x, y: sd_circle(x, y, cx, cy, r))


def capsule(fb, ax, ay, bx, by, r, c):
    draw_shape(fb, min(ax, bx) - r, min(ay, by) - r, max(ax, bx) + r, max(ay, by) + r, c,
               lambda x, y: sd_capsule(x, y, ax, ay, bx, by, r))


def new_fb(color):
    return [[color] * S for _ in range(S)]


# ─── Screens (mirror of the firmware) ─────────────────────────────────────────

GEAR_TEETH, GEAR_R_TIP, GEAR_R_BODY, GEAR_R_HOLE = 8, 70.0, 52.0, 21.0
TOOTH_R_BASE, TOOTH_HALF_BASE, TOOTH_HALF_TIP, TOOTH_ROUND = 45.0, 13.5, 9.0, 3.0
GEAR_BOX = 144


def gear(angle):
    fb = new_fb(C_BLACK)
    tc = [math.cos(angle + k * 2 * math.pi / GEAR_TEETH) for k in range(GEAR_TEETH)]
    ts = [math.sin(angle + k * 2 * math.pi / GEAR_TEETH) for k in range(GEAR_TEETH)]
    he = (GEAR_R_TIP - TOOTH_R_BASE) / 2
    um = (GEAR_R_TIP + TOOTH_R_BASE) / 2
    x0 = (S - GEAR_BOX) // 2
    for y in range(x0, x0 + GEAR_BOX):
        dy = y + 0.5 - CY
        for x in range(x0, x0 + GEAR_BOX):
            dx = x + 0.5 - CX
            r = math.hypot(dx, dy)
            if r >= GEAR_R_TIP + 1 or r <= GEAR_R_HOLE - 1:
                continue
            best = max(range(GEAR_TEETH), key=lambda k: dx * tc[k] + dy * ts[k])
            u = dx * tc[best] + dy * ts[best]
            v = -dx * ts[best] + dy * tc[best]
            d_tooth = sd_trapezoid(v, u - um, TOOTH_HALF_BASE - TOOTH_ROUND,
                                   TOOTH_HALF_TIP - TOOTH_ROUND, he - TOOTH_ROUND) - TOOTH_ROUND
            plot(fb, x, y, max(min(r - GEAR_R_BODY, d_tooth), GEAR_R_HOLE - r), C_ORANGE)
    return fb


def attention():
    fb = new_fb(C_RED)
    capsule(fb, CX, 62, CX, 132, 14, C_WHITE)
    disc(fb, CX, 172, 15, C_WHITE)
    return fb


def done(t=1.0):
    fb = new_fb(C_GREEN)
    a, b, c, r = (70, 124), (104, 158), (172, 90), 13
    l1, l2 = math.dist(a, b), math.dist(b, c)
    length = t * (l1 + l2)
    k1 = min(length, l1) / l1
    k2 = min((length - l1) / l2, 1.0) if length > l1 else -1
    p = (a[0] + (b[0] - a[0]) * k1, a[1] + (b[1] - a[1]) * k1)
    q = (b[0] + (c[0] - b[0]) * k2, b[1] + (c[1] - b[1]) * k2)

    def sdf(x, y):
        d = sd_capsule(x, y, *a, *p, r)
        return min(d, sd_capsule(x, y, *b, *q, r)) if k2 >= 0 else d

    draw_shape(fb, a[0] - r, c[1] - r, c[0] + r, b[1] + r, C_WHITE, sdf)
    return fb


DIGIT_SEGS = [0b0111111, 0b0000110, 0b1011011, 0b1001111, 0b1100110,
              0b1101101, 0b1111101, 0b0000111, 0b1111111, 0b1101111]


def clock(sec_of_day):
    fb = new_fb(C_BLACK)
    w, h, seg_r = 30, 58, 4
    m, g = h / 2, seg_r + 3.5
    segs = [(g, 0, w - g, 0), (w, g, w, m - g), (w, m + g, w, h - g), (g, h, w - g, h),
            (0, m + g, 0, h - g), (0, g, 0, m - g), (g, m, w - g, m)]
    hh, mm, ss = sec_of_day // 3600, (sec_of_day // 60) % 60, sec_of_day % 60
    for ox, digit in zip([34, 76, 134, 176], [hh // 10, hh % 10, mm // 10, mm % 10]):
        for i, (ax, ay, bx, by) in enumerate(segs):
            if DIGIT_SEGS[digit] & (1 << i):
                capsule(fb, ox + ax, CY - h / 2 + ay, ox + bx, CY - h / 2 + by, seg_r, C_CLOCK)
    disc(fb, CX, CY - 12, seg_r, C_CLOCK)
    disc(fb, CX, CY + 12, seg_r, C_CLOCK)
    ring_r = 106
    draw_shape(fb, CX - ring_r, CY - ring_r, CX + ring_r, CY + ring_r, C_TRACK,
               lambda x, y: abs(math.hypot(x - CX, y - CY) - ring_r) - 0.75)
    a = ss * 2 * math.pi / 60 - math.pi / 2
    disc(fb, CX + ring_r * math.cos(a), CY + ring_r * math.sin(a), 4.5, C_ORANGE)
    return fb


# ─── Output ───────────────────────────────────────────────────────────────────

def to_image(fb, scale=1):
    arr = np.array(fb, dtype=np.uint32)
    rgb = np.stack([((arr >> 11) & 0x1F) * 255 // 31,
                    ((arr >> 5) & 0x3F) * 255 // 63,
                    (arr & 0x1F) * 255 // 31], -1).astype(np.uint8)
    img = Image.fromarray(rgb).resize((S * scale, S * scale), Image.LANCZOS)
    mask = Image.new("L", img.size, 0)
    ImageDraw.Draw(mask).ellipse((0, 0, img.size[0] - 1, img.size[1] - 1), fill=255)
    out = Image.new("RGBA", img.size, (0, 0, 0, 0))
    out.paste(img, (0, 0), mask)
    return out


def font(size):
    for path in ("/System/Library/Fonts/SFNS.ttf", "/System/Library/Fonts/Helvetica.ttc",
                 "/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf"):
        try:
            return ImageFont.truetype(path, size)
        except OSError:
            continue
    return ImageFont.load_default()


def main():
    out_dir = sys.argv[1] if len(sys.argv) > 1 else os.path.join(os.path.dirname(__file__), "..", "docs")
    os.makedirs(out_dir, exist_ok=True)

    screens = [("working", gear(0.0)), ("attention", attention()),
               ("done", done()), ("idle", clock(14 * 3600 + 5 * 60 + 33))]
    pad, label_h = 24, 36
    sheet = Image.new("RGBA", (len(screens) * (S + pad) + pad, S + 2 * pad + label_h), (0, 0, 0, 0))
    draw = ImageDraw.Draw(sheet)
    f = font(20)
    for i, (name, fb) in enumerate(screens):
        x = pad + i * (S + pad)
        sheet.paste(to_image(fb), (x, pad))
        tw = draw.textlength(name, font=f)
        draw.text((x + (S - tw) / 2, pad + S + 10), name, font=f, fill=(128, 128, 128, 255))
    sheet.save(os.path.join(out_dir, "states.png"))

    # Seamless loop: the gear is 8-fold symmetric, so one tooth (45°) is a full cycle.
    frames = [to_image(gear(i / 14 * 2 * math.pi / GEAR_TEETH)) for i in range(14)]
    bg = Image.new("RGBA", (S, S), (255, 255, 255, 0))
    gif_frames = [Image.alpha_composite(bg, fr).convert("RGB").convert("P", palette=Image.ADAPTIVE)
                  for fr in frames]
    gif_frames[0].save(os.path.join(out_dir, "working.gif"), save_all=True,
                       append_images=gif_frames[1:], duration=33, loop=0, disposal=2)
    print("written:", os.path.join(out_dir, "states.png"), os.path.join(out_dir, "working.gif"))


if __name__ == "__main__":
    main()
