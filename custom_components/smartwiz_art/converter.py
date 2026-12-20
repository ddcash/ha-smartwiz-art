"""Turn arbitrary images into the frame's Spectra 6 ``.s6`` format.

Ported from the vendor's ``convert_image_*.py`` scripts (Apache-2.0) with
added orientation handling, fit modes (cover/contain/stretch) and a preview
render of what the e-paper will actually show. Pure Pillow, CPU bound: call it
from an executor.
"""

from __future__ import annotations

import io
from dataclasses import dataclass

from PIL import Image, ImageDraw, ImageFont, ImageOps

from .const import (
    FIT_CONTAIN,
    FIT_COVER,
    FIT_STRETCH,
    MOUNT_LANDSCAPE,
    MOUNT_PORTRAIT_CCW,
    MOUNT_PORTRAIT_CW,
    PanelSpec,
)
from .stucki_dither import (
    apply_gamma,
    boost_saturation,
    is_flat_color_image,
    nearest_color_quantize,
    normalize_black_point,
    stucki_dither_quantize,
)


@dataclass
class ConvertedImage:
    s6: bytes
    preview_png: bytes


def fit_image(
    img: Image.Image,
    panel: PanelSpec,
    fit: str = FIT_COVER,
    rotate: int = 0,
    mount: str = MOUNT_LANDSCAPE,
) -> Image.Image:
    """Normalise ``img`` to exactly panel.width x panel.height RGB.

    ``mount`` says how the frame hangs. For portrait mounts the photo is laid out
    on a portrait canvas and that canvas is rotated onto the landscape raster, so
    every photo - portrait or landscape - appears upright.
    """
    img = ImageOps.exif_transpose(img)
    if img.mode in ("RGBA", "LA", "P"):
        img = img.convert("RGBA")
        background = Image.new("RGBA", img.size, (255, 255, 255, 255))
        img = Image.alpha_composite(background, img)
    img = img.convert("RGB")

    if rotate:
        # PIL rotates counter-clockwise; the option is clockwise degrees.
        img = img.rotate(-rotate, expand=True)

    portrait = mount in (MOUNT_PORTRAIT_CW, MOUNT_PORTRAIT_CCW)
    size = (panel.height, panel.width) if portrait else (panel.width, panel.height)
    if fit == FIT_STRETCH:
        out = img.resize(size, Image.LANCZOS)
    elif fit == FIT_CONTAIN:
        inner = ImageOps.contain(img, size, Image.LANCZOS)
        out = Image.new("RGB", size, (255, 255, 255))
        out.paste(inner, ((size[0] - inner.width) // 2, (size[1] - inner.height) // 2))
    else:
        out = ImageOps.fit(img, size, Image.LANCZOS, centering=(0.5, 0.45))
    if mount == MOUNT_PORTRAIT_CW:
        out = out.transpose(Image.ROTATE_270)  # stored image = photo turned 90 deg clockwise
    elif mount == MOUNT_PORTRAIT_CCW:
        out = out.transpose(Image.ROTATE_90)
    return out


def quantize(img: Image.Image, panel: PanelSpec, flat: bool | None = None) -> list[int]:
    """Return a palette index for every pixel (row-major)."""
    palette = list(panel.palette_rgb)
    if flat is None:
        flat = is_flat_color_image(img)
    if flat:
        return nearest_color_quantize(img, palette)
    img = normalize_black_point(
        img,
        low_percentile=panel.black_point_percentile,
        fade_to=panel.black_point_fade_to,
    )
    img = apply_gamma(img, panel.gamma)
    img = boost_saturation(img, panel.saturation_boost)
    kwargs = {"diffusion_strength": panel.diffusion_strength}
    if panel.min_single_dist_for_blend is not None:
        kwargs["min_single_dist_for_blend"] = panel.min_single_dist_for_blend
    return stucki_dither_quantize(img, palette, **kwargs)


def indices_to_s6(indices: list[int], panel: PanelSpec) -> bytes:
    """Pack two 4-bit colour codes per byte, high nibble first."""
    codes = panel.palette_code
    out = bytearray((len(indices) + 1) // 2)
    for pos, idx in enumerate(indices):
        code = codes[idx]
        if pos & 1:
            out[pos >> 1] |= code
        else:
            out[pos >> 1] = code << 4
    return bytes(out)


def render_preview(indices: list[int], panel: PanelSpec) -> bytes:
    """PNG of the dithered result using the panel's real ink colours."""
    img = Image.new("P", (panel.width, panel.height))
    flat_palette: list[int] = []
    for rgb in panel.palette_rgb:
        flat_palette.extend(rgb)
    img.putpalette(flat_palette)
    img.frombytes(bytes(indices))
    buf = io.BytesIO()
    img.convert("RGB").save(buf, format="PNG", optimize=True)
    return buf.getvalue()


def convert_bytes(
    data: bytes,
    panel: PanelSpec,
    fit: str = FIT_COVER,
    rotate: int = 0,
    mount: str = MOUNT_LANDSCAPE,
) -> ConvertedImage:
    """Full pipeline: decode -> fit -> dither -> ``.s6`` + preview PNG."""
    with Image.open(io.BytesIO(data)) as src:
        # Judge flatness before resampling (matches the vendor scripts).
        probe = src.convert("RGB")
        flat = is_flat_color_image(probe)
        img = fit_image(src, panel, fit=fit, rotate=rotate, mount=mount)
    indices = quantize(img, panel, flat=flat)
    preview = render_preview(indices, panel)
    if mount != MOUNT_LANDSCAPE:  # show the preview the way the frame hangs
        with Image.open(io.BytesIO(preview)) as p:
            p = p.transpose(Image.ROTATE_90 if mount == MOUNT_PORTRAIT_CW else Image.ROTATE_270)
            buf = io.BytesIO()
            p.save(buf, format="PNG")
            preview = buf.getvalue()
    return ConvertedImage(s6=indices_to_s6(indices, panel), preview_png=preview)


def render_text_card(
    panel: PanelSpec,
    title: str | None,
    message: str,
    background: tuple[int, int, int] = (255, 255, 255),
    foreground: tuple[int, int, int] = (0, 0, 0),
    accent: tuple[int, int, int] = (134, 0, 0),
) -> bytes:
    """Render a simple text card (PNG bytes) sized for the panel."""
    img = Image.new("RGB", (panel.width, panel.height), background)
    draw = ImageDraw.Draw(img)
    scale = panel.width / 800

    def font(size: int) -> ImageFont.ImageFont:
        try:
            return ImageFont.load_default(size=int(size * scale))
        except TypeError:  # very old Pillow
            return ImageFont.load_default()

    margin = int(40 * scale)
    y = margin
    if title:
        title_font = font(56)
        draw.text((margin, y), title, fill=accent, font=title_font)
        y += int(56 * scale) + int(18 * scale)
        draw.rectangle(
            (margin, y, panel.width - margin, y + max(2, int(4 * scale))), fill=accent
        )
        y += int(30 * scale)

    body_font = font(38)
    max_w = panel.width - 2 * margin
    line_h = int(38 * scale * 1.3)
    for paragraph in message.split("\n"):
        words = paragraph.split(" ")
        line = ""
        for word in words:
            trial = f"{line} {word}".strip()
            if draw.textlength(trial, font=body_font) <= max_w:
                line = trial
            else:
                draw.text((margin, y), line, fill=foreground, font=body_font)
                y += line_h
                line = word
        draw.text((margin, y), line, fill=foreground, font=body_font)
        y += line_h
        if y > panel.height - margin:
            break

    buf = io.BytesIO()
    img.save(buf, format="PNG")
    return buf.getvalue()
