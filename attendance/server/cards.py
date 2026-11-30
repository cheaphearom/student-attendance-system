"""
Image cards for Telegram messages (check-in, check-out, unknown card, test).

Drawn with Pillow using the bundled Kantumruy Pro font, which covers Khmer and
Latin. Pillow's raqm layout engine shapes Khmer correctly (subscripts, vowels).
"""
import io
import os
from functools import lru_cache

from PIL import Image, ImageDraw, ImageFont, features

HERE = os.path.dirname(os.path.abspath(__file__))
FONT_PATH = os.path.join(HERE, "static", "fonts", "KantumruyPro.ttf")
LOGO_PATH = os.path.join(HERE, "static", "logo.png")

W, H = 1000, 460
INK, MUTE, LINE, PAPER = (15, 23, 42), (100, 116, 139), (226, 232, 240), (255, 255, 255)
THEMES = {  # band gradient (left, right), pill background, pill text
    "ontime":  ((22, 163, 74), (21, 128, 61), (220, 252, 231), (21, 128, 61)),
    "late":    ((245, 158, 11), (217, 119, 6), (254, 243, 199), (180, 83, 9)),
    "out":     ((59, 130, 246), (29, 78, 216), (219, 234, 254), (29, 78, 216)),
    "unknown": ((239, 68, 68), (185, 28, 28), (254, 226, 226), (185, 28, 28)),
    "info":    ((59, 130, 246), (29, 78, 216), (219, 234, 254), (29, 78, 216)),
}
LAYOUT = ImageFont.Layout.RAQM if features.check("raqm") else ImageFont.Layout.BASIC


@lru_cache(maxsize=32)
def font(size, weight="Regular"):
    f = ImageFont.truetype(FONT_PATH, size, layout_engine=LAYOUT)
    try:
        f.set_variation_by_name(weight)
    except Exception:
        pass
    return f


@lru_cache(maxsize=1)
def logo(size):
    try:
        return Image.open(LOGO_PATH).convert("RGBA").resize((size, size), Image.LANCZOS)
    except Exception:
        return None


def fit(draw, text, size, weight, max_w, min_size=24):
    """Largest font (down to min_size) that fits max_w; then ellipsis if still too long."""
    while size > min_size and draw.textlength(text, font=font(size, weight)) > max_w:
        size -= 2
    f = font(size, weight)
    while text and draw.textlength(text, font=f) > max_w:
        text = text[:-2] + "…"
    return text, f


def render_card(kind, school, name, sub, big, date_line, status, header="Attendance"):
    """Return PNG bytes. kind: ontime | late | out | unknown | info."""
    left, right, pill_bg, pill_fg = THEMES.get(kind, THEMES["info"])
    img = Image.new("RGB", (W, H), PAPER)
    d = ImageDraw.Draw(img)

    # header band with a horizontal gradient
    band = 136
    for x in range(W):
        t = x / (W - 1)
        d.line([(x, 0), (x, band)], fill=tuple(int(left[i] + (right[i] - left[i]) * t) for i in range(3)))
    lg = logo(84)
    if lg:
        img.paste(lg, (40, 26), lg)
    s_text, s_font = fit(d, school, 34, "Bold", W - 144 - 300)
    d.text((144, 30), s_text, font=s_font, fill=(255, 255, 255))
    d.text((144, 76), header, font=font(24, "Medium"), fill=(255, 255, 255, 220))

    # status pill in the band (right)
    pf = font(30, "Bold")
    tw = d.textlength(status, font=pf)
    px1, py1 = W - 40, 44
    px0, py0 = px1 - tw - 52, py1 + 50
    d.rounded_rectangle([px0, py1 - 0, px1, py0], radius=25, fill=(255, 255, 255))
    d.ellipse([px0 + 18, py1 + 19, px0 + 30, py1 + 31], fill=pill_fg)
    d.text((px0 + 38, py1 + 5), status, font=pf, fill=pill_fg)

    # name + sub line
    n_text, n_font = fit(d, name, 62, "Bold", W - 80, 34)
    d.text((40, band + 30), n_text, font=n_font, fill=INK)
    if sub:
        s2, f2 = fit(d, sub, 30, "Regular", W - 80)
        d.text((40, band + 118), s2, font=f2, fill=MUTE)

    # divider + time + date
    d.line([(40, band + 182), (W - 40, band + 182)], fill=LINE, width=2)
    d.text((40, band + 196), big, font=font(80, "Bold"), fill=pill_fg)
    bw = d.textlength(big, font=font(80, "Bold"))
    dl, df = fit(d, date_line, 28, "Medium", W - 80 - bw - 40)
    d.text((40 + bw + 32, band + 238), dl, font=df, fill=MUTE)

    # thin accent line at the bottom
    d.rectangle([0, H - 10, W, H], fill=right)
    out = io.BytesIO()
    img.save(out, "PNG", optimize=True)
    return out.getvalue()
