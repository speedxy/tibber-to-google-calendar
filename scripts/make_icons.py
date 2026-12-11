"""Erzeugt die Dashboard-Icons (Home-Bildschirm, Favicon) aus einer Zeichnung.

Motiv: Blitz vor Preisbalken, Verlauf Blau → Grün (Farben der Seite).
Braucht Pillow (nicht in requirements.txt, nur zum Neuerzeugen):

    python3 scripts/make_icons.py

Schreibt nach src/tibber_charge/dashboard/static/: icon-180.png
(apple-touch-icon), icon-192.png, icon-512.png und icon.svg. Inhalt liegt im
sicheren Kreis (80 % Durchmesser), damit Android ihn als „maskable“ beschneiden darf.
"""
from __future__ import annotations

import os

from PIL import Image, ImageDraw

OUT = os.path.join(os.path.dirname(__file__), "..", "src", "tibber_charge", "dashboard", "static")
SS = 4            # Supersampling
UNIT = 512        # Zeichenraster

TOP_LEFT = (43, 127, 224)       # #2b7fe0
BOTTOM_RIGHT = (0, 168, 136)    # #00a888
BOLT = [(300, 84), (152, 290), (244, 290), (210, 428), (360, 214), (268, 214)]
BARS = [(136, 180, 246), (202, 246, 300), (268, 312, 336), (334, 378, 272)]  # x0, x1, top
BAR_BOTTOM = 400


def _gradient(size: int) -> Image.Image:
    # Diagonaler Verlauf: Mittel aus senkrechtem und waagerechtem Verlauf
    v = Image.linear_gradient("L")
    mask = Image.blend(v, v.rotate(90), 0.5).resize((size, size))
    return Image.composite(Image.new("RGB", (size, size), BOTTOM_RIGHT),
                           Image.new("RGB", (size, size), TOP_LEFT), mask)


def draw(px: int) -> Image.Image:
    size = px * SS
    k = size / UNIT
    img = _gradient(size).convert("RGBA")
    layer = Image.new("RGBA", (size, size), (0, 0, 0, 0))
    d = ImageDraw.Draw(layer)
    r = 10 * k
    for x0, x1, top in BARS:
        d.rounded_rectangle((x0 * k, top * k, x1 * k, BAR_BOTTOM * k), radius=r, fill=(255, 255, 255, 80))
    img = Image.alpha_composite(img, layer)

    shadow = Image.new("RGBA", (size, size), (0, 0, 0, 0))
    ImageDraw.Draw(shadow).polygon([(x * k + 6 * k, y * k + 8 * k) for x, y in BOLT], fill=(0, 40, 60, 60))
    img = Image.alpha_composite(img, shadow)

    bolt = Image.new("RGBA", (size, size), (0, 0, 0, 0))
    bd = ImageDraw.Draw(bolt)
    pts = [(x * k, y * k) for x, y in BOLT]
    bd.polygon(pts, fill="white")
    bd.line(pts + [pts[0]], fill="white", width=int(14 * k), joint="curve")
    img = Image.alpha_composite(img, bolt)
    return img.convert("RGB").resize((px, px), Image.LANCZOS)


def svg() -> str:
    bars = "".join(
        f'<rect x="{x0}" y="{top}" width="{x1 - x0}" height="{BAR_BOTTOM - top}" rx="10" fill="#fff" fill-opacity=".31"/>'
        for x0, x1, top in BARS
    )
    pts = " ".join(f"{x},{y}" for x, y in BOLT)
    return (
        '<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 512 512">'
        '<defs><linearGradient id="g" x1="0" y1="0" x2="1" y2="1">'
        '<stop offset="0" stop-color="#2b7fe0"/><stop offset="1" stop-color="#00a888"/></linearGradient></defs>'
        f'<rect width="512" height="512" rx="112" fill="url(#g)"/>{bars}'
        f'<polygon points="{pts}" fill="#fff" stroke="#fff" stroke-width="14" stroke-linejoin="round"/>'
        "</svg>\n"
    )


if __name__ == "__main__":
    for px in (180, 192, 512):
        draw(px).save(os.path.join(OUT, f"icon-{px}.png"), optimize=True)
    with open(os.path.join(OUT, "icon.svg"), "w") as f:
        f.write(svg())
    print("Icons geschrieben nach", os.path.normpath(OUT))
