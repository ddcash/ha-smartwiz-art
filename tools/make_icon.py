"""Render the integration icon (an e-paper frame showing a Spectra 6 scene).

Usage: python tools/make_icon.py   (writes custom_components/smartwiz_art/brand/*.png)
"""
from pathlib import Path

from PIL import Image, ImageDraw

OUT = Path(__file__).resolve().parent.parent / "custom_components" / "smartwiz_art" / "brand"
S = 4  # supersample

# Spectra 6 palette
BLACK, WHITE = (24, 24, 28), (245, 243, 236)
RED, YELLOW, GREEN, BLUE = (196, 40, 40), (246, 200, 30), (52, 140, 72), (36, 84, 176)


def render(size: int) -> Image.Image:
    n = size * S
    img = Image.new("RGBA", (n, n), (0, 0, 0, 0))
    d = ImageDraw.Draw(img)
    u = n / 100

    def box(x0, y0, x1, y1):
        return [x0 * u, y0 * u, x1 * u, y1 * u]

    # frame (portrait-ish, slight bezel) with soft background tile
    d.rounded_rectangle(box(0, 0, 100, 100), radius=22 * u, fill=(40, 52, 78, 255))
    d.rounded_rectangle(box(14, 12, 86, 88), radius=6 * u, fill=BLACK)
    d.rounded_rectangle(box(19, 17, 81, 83), radius=2.5 * u, fill=WHITE)

    # picture area 19..81 x 17..83
    d.rectangle(box(19, 17, 81, 62), fill=BLUE)            # sky
    d.ellipse(box(55, 24, 73, 42), fill=YELLOW)            # sun
    d.polygon([(19 * u, 62 * u), (40 * u, 34 * u), (62 * u, 62 * u)], fill=GREEN)
    d.polygon([(46 * u, 62 * u), (64 * u, 42 * u), (81 * u, 62 * u)], fill=RED)
    d.rectangle(box(19, 62, 81, 83), fill=GREEN)
    d.rectangle(box(19, 62, 81, 66), fill=BLACK)
    # tiny dither dots along the horizon (e-paper hint)
    for i in range(0, 62, 6):
        d.rectangle(box(19 + i, 70, 22 + i, 73), fill=YELLOW if (i // 6) % 2 else WHITE)

    return img.resize((size, size), Image.LANCZOS)


def main() -> None:
    OUT.mkdir(parents=True, exist_ok=True)
    render(256).save(OUT / "icon.png")
    render(512).save(OUT / "icon@2x.png")
    # logo: icon + wordmark-free square is fine; use a wide canvas
    for scale, name in ((1, "logo.png"), (2, "logo@2x.png")):
        h = 256 * scale
        logo = Image.new("RGBA", (h * 2, h), (0, 0, 0, 0))
        ic = render(h)
        logo.paste(ic, ((h * 2 - h) // 2, 0), ic)
        logo.save(OUT / name)
    print("wrote", sorted(p.name for p in OUT.iterdir()))


if __name__ == "__main__":
    main()
