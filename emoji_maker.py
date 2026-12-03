"""Matnli, yaltiraydigan (animatsiyali) custom emoji yasaydi.

Natija: 100x100, VP9 + alpha, 2 soniya, 30 fps, 256 KB dan kichik .webm
(Telegram custom emoji talablari).
"""
import hashlib
import math
import os
import shutil
import subprocess
import tempfile

import numpy as np
from PIL import Image, ImageDraw, ImageFont

BASE_DIR = os.path.dirname(os.path.abspath(__file__))

SIZE = 100          # Telegram custom emoji o'lchami
SS = 4              # silliqlash uchun kattalashtirish
W = SIZE * SS
FPS = 30
FRAMES = 60         # 2 soniya
MAX_BYTES = 256 * 1024

STYLES = {
    "red":    {"title": "🔴 Qizil",     "kind": "frame",  "color": (235, 28, 36)},
    "green":  {"title": "🟢 Yashil",    "kind": "frame",  "color": (40, 220, 40)},
    "blue":   {"title": "🔵 Ko'k",      "kind": "frame",  "color": (40, 90, 240)},
    "orange": {"title": "🟠 To'q sariq", "kind": "frame", "color": (255, 135, 20)},
    "purple": {"title": "🟣 Binafsha",  "kind": "frame",  "color": (175, 70, 235)},
    "ticket": {"title": "🎫 Bilet",     "kind": "ticket", "color": (110, 80, 50)},
}

FONT_CANDIDATES = [
    os.path.join(BASE_DIR, "fonts", "font.ttf"),
    "/usr/share/fonts/truetype/dejavu/DejaVuSansCondensed-Bold.ttf",
    "/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf",
]


def _load_font(size):
    for path in FONT_CANDIDATES:
        if os.path.exists(path):
            return ImageFont.truetype(path, size)
    return ImageFont.load_default()


def _fit_text(draw, text, max_w, max_h):
    size = max_h
    while size > 10:
        font = _load_font(size)
        l, t, r, b = draw.textbbox((0, 0), text, font=font)
        if (r - l) <= max_w and (b - t) <= max_h:
            return font, (l, t, r, b)
        size -= 2
    font = _load_font(10)
    return font, draw.textbbox((0, 0), text, font=font)


def _box():
    margin = 2 * SS
    h = 46 * SS
    y0 = (W - h) // 2
    return (margin, y0, W - margin, y0 + h)


def _draw_base(text, style_key):
    """Yaltiramaydigan asosiy rasm (RGBA, W x W)."""
    style = STYLES[style_key]
    img = Image.new("RGBA", (W, W), (0, 0, 0, 0))
    d = ImageDraw.Draw(img)
    x0, y0, x1, y1 = _box()
    color = style["color"]

    if style["kind"] == "frame":
        bw = 5 * SS
        d.rounded_rectangle((x0, y0, x1, y1), radius=7 * SS,
                            fill=(0, 0, 0, 90), outline=color + (255,), width=bw)
        text_color = color + (255,)
        pad = bw + 3 * SS
    else:  # ticket
        bw = 2 * SS
        d.rounded_rectangle((x0, y0, x1, y1), radius=4 * SS,
                            fill=(205, 170, 115, 255), outline=(120, 85, 45, 255), width=bw)
        # teshikchalar (perforatsiya) chizig'i
        inset = 4 * SS
        step = 5 * SS
        r = SS * 0.9
        x = x0 + inset
        while x <= x1 - inset:
            for yy in (y0 + inset, y1 - inset):
                d.ellipse((x - r, yy - r, x + r, yy + r), fill=(245, 225, 185, 255))
            x += step
        y = y0 + inset
        while y <= y1 - inset:
            for xx in (x0 + inset, x1 - inset):
                d.ellipse((xx - r, y - r, xx + r, y + r), fill=(245, 225, 185, 255))
            y += step
        text_color = color + (255,)
        pad = inset + 4 * SS

    max_w = (x1 - x0) - 2 * pad
    max_h = (y1 - y0) - 2 * pad
    font, (l, t, r_, b) = _fit_text(d, text, max_w, max_h)
    cx = (x0 + x1) / 2 - (l + r_) / 2
    cy = (y0 + y1) / 2 - (t + b) / 2
    d.text((cx, cy), text, font=font, fill=text_color)
    return img


def _sparkle_points(text):
    seed = int(hashlib.md5(text.encode()).hexdigest()[:8], 16)
    rnd = np.random.default_rng(seed)
    x0, y0, x1, y1 = _box()
    pts = []
    for i in range(3):
        pts.append((
            float(rnd.uniform(x0 + 10 * SS, x1 - 10 * SS)),
            float(rnd.uniform(y0 + 6 * SS, y1 - 6 * SS)),
            i / 3.0 + float(rnd.uniform(0, 0.15)),
        ))
    return pts


def _star(draw, x, y, s):
    if s < 1:
        return
    k = 0.22
    pts = [(x, y - s), (x + s * k, y - s * k), (x + s, y), (x + s * k, y + s * k),
           (x, y + s), (x - s * k, y + s * k), (x - s, y), (x - s * k, y - s * k)]
    draw.polygon(pts, fill=(255, 255, 255, 255))


def _render_frames(text, style_key, outdir):
    base = _draw_base(text, style_key)
    arr = np.asarray(base).astype(np.float32)
    rgb, alpha = arr[..., :3], arr[..., 3] / 255.0
    solid = np.clip((alpha - 0.5) / 0.5, 0, 1)  # faqat qalin chiziq va harflar yaltiraydi

    yy, xx = np.mgrid[0:W, 0:W].astype(np.float32)
    diag = (xx + 0.6 * yy) / (W + 0.6 * W)
    sparkles = _sparkle_points(text)

    for k in range(FRAMES):
        pos = -0.25 + 1.5 * (k / FRAMES)
        glow = np.exp(-(((diag - pos) / 0.07) ** 2)) * 0.9 * solid
        out_rgb = rgb * (1 - glow[..., None]) + 255.0 * glow[..., None]
        frame = np.dstack([out_rgb, arr[..., 3]]).clip(0, 255).astype(np.uint8)
        im = Image.fromarray(frame, "RGBA")

        layer = Image.new("RGBA", (W, W), (0, 0, 0, 0))
        ld = ImageDraw.Draw(layer)
        for sx, sy, off in sparkles:
            ph = (k / FRAMES + off) % 1.0
            _star(ld, sx, sy, 7 * SS * math.sin(math.pi * ph) ** 2)
        im = Image.alpha_composite(im, layer)

        im = im.resize((SIZE, SIZE), Image.LANCZOS)
        im.save(os.path.join(outdir, f"f_{k:03d}.png"))


def _ffmpeg_exe():
    exe = shutil.which("ffmpeg")
    if exe:
        return exe
    import imageio_ffmpeg
    return imageio_ffmpeg.get_ffmpeg_exe()


def make_webm(text, style_key, out_path):
    """text + style -> out_path (.webm). Xatolikda Exception ko'taradi."""
    if style_key not in STYLES:
        raise ValueError("noto'g'ri stil")
    ffmpeg = _ffmpeg_exe()
    tmp = tempfile.mkdtemp(prefix="emoji_")
    try:
        _render_frames(text, style_key, tmp)
        for crf in (32, 38, 44, 50):
            cmd = [
                ffmpeg, "-y", "-loglevel", "error",
                "-framerate", str(FPS), "-i", os.path.join(tmp, "f_%03d.png"),
                "-c:v", "libvpx-vp9", "-pix_fmt", "yuva420p",
                "-b:v", "0", "-crf", str(crf), "-auto-alt-ref", "0",
                "-an", "-t", "2.9", out_path,
            ]
            subprocess.run(cmd, check=True)
            if os.path.getsize(out_path) <= MAX_BYTES:
                return out_path
        raise RuntimeError("fayl 256 KB dan katta chiqdi")
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


if __name__ == "__main__":
    import sys
    t = (sys.argv[1] if len(sys.argv) > 1 else "UYDA").upper()
    s = sys.argv[2] if len(sys.argv) > 2 else "red"
    print(make_webm(t, s, f"test_{s}.webm"))
