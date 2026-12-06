"""Generate assets/atlasmusic.ico: a crimson 4-point sparkle on the app's night background.

Run: python packaging/make_icon.py   (Pillow). Deterministic; re-run after design changes.
"""
import math
import os

from PIL import Image, ImageDraw, ImageFilter

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
OUT = os.path.join(ROOT, 'assets', 'atlasmusic.ico')
SIZES = [16, 20, 24, 32, 40, 48, 64, 128, 256]
BG = (8, 8, 13, 255)          # #08080D
CORE = (255, 36, 79, 255)     # #FF244F
GLOW = (176, 0, 53)           # #B00035


def sparkle(draw, cx, cy, r, waist, fill):
    pts = []
    for i in range(8):
        ang = math.pi / 2 - i * math.pi / 4
        rad = r if i % 2 == 0 else r * waist
        pts.append((cx + rad * math.cos(ang), cy - rad * math.sin(ang)))
    draw.polygon(pts, fill=fill)


def render(size: int) -> Image.Image:
    s = 1024                                    # draw large, downsample (anti-aliasing)
    img = Image.new('RGBA', (s, s), (0, 0, 0, 0))
    d = ImageDraw.Draw(img)
    pad = s * 0.04
    d.rounded_rectangle([pad, pad, s - pad, s - pad], radius=s * 0.22, fill=BG)
    glow = Image.new('RGBA', (s, s), (0, 0, 0, 0))
    gd = ImageDraw.Draw(glow)
    gd.ellipse([s * 0.22, s * 0.22, s * 0.78, s * 0.78], fill=GLOW + (150,))
    glow = glow.filter(ImageFilter.GaussianBlur(s * 0.08))
    img.alpha_composite(glow)
    d = ImageDraw.Draw(img)
    sparkle(d, s / 2, s / 2, s * 0.40, 0.16, CORE)
    sparkle(d, s / 2, s / 2, s * 0.16, 0.30, (255, 225, 232, 255))
    if size >= 32:                              # tiny companion star (dropped at 16/24 px for clarity)
        sparkle(d, s * 0.76, s * 0.25, s * 0.08, 0.25, (240, 236, 232, 230))
    return img.resize((size, size), Image.LANCZOS)


def main() -> str:
    os.makedirs(os.path.dirname(OUT), exist_ok=True)
    big = render(256)
    big.save(OUT, format='ICO', sizes=[(n, n) for n in SIZES],
             append_images=[render(n) for n in SIZES if n != 256])
    render(256).save(os.path.join(ROOT, 'assets', 'atlasmusic.png'))
    return OUT


if __name__ == '__main__':
    print(main())
