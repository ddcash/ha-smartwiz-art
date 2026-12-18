"""Pure-Python Stucki (serpentine) error-diffusion dithering + nearest-color
quantization to a fixed palette.

This is a standalone reimplementation of the "6: Stucki Serpentine" dither
mode previously obtained from libEink_Spectra6_render -- that library cannot
be bundled into tools/sdk for licensing reasons, so the dithering itself is
reimplemented here from the published Stucki (1981) error-diffusion kernel,
which is a public algorithm, not E Ink's code.

No ImageMagick / ctypes / external-library dependency: only Pillow (already
used by the other convert_image_*.py scripts) is used, and only for image
loading/resizing/rotation, never for dithering.

Speed is not a concern here (images are pre-converted offline), so this
favors a straightforward, easy-to-verify implementation over a fast one.
"""

import math
from typing import List, Sequence, Tuple

from PIL import Image

RGB = Tuple[int, int, int]

# Stucki error-diffusion kernel (denominator 42). Offsets are (dx, dy, weight)
# relative to the pixel currently being quantized; dx is expressed in the
# current scan direction (see x_step below) so the kernel is automatically
# mirrored on serpentine (right-to-left) rows.
#
#           *   8   4
#   2   4   8   4   2
#   1   2   4   2   1
#
STUCKI_KERNEL: Tuple[Tuple[int, int, int], ...] = (
    (1, 0, 8), (2, 0, 4),
    (-2, 1, 2), (-1, 1, 4), (0, 1, 8), (1, 1, 4), (2, 1, 2),
    (-2, 2, 1), (-1, 2, 2), (0, 2, 4), (1, 2, 2), (2, 2, 1),
)
STUCKI_DIVISOR = 42


def apply_gamma(img: Image.Image, gamma: float) -> Image.Image:
    """Brightens (gamma < 1) or darkens (gamma > 1) an RGB image before
    quantization: new = 255 * (old / 255) ** gamma.

    These sparse e-paper palettes have no gray tones, so a pixel just
    slightly darker than mid-gray has nowhere to go but black -- on a
    typical photo this pulls the whole image darker than the source. A
    gamma < 1 lifts shadows/midtones (while leaving black and white fixed)
    so more of them land on a brighter palette color instead.
    """
    if gamma == 1.0:
        return img
    lut = [min(255, round(255 * ((i / 255) ** gamma))) for i in range(256)]
    return img.point(lut * len(img.getbands()))


def normalize_black_point(img: Image.Image, low_percentile: float = 0.5,
                           fade_to: int = 150) -> Image.Image:
    """Independently corrects each of R/G/B's black-point floor -- but with
    the correction strength fading smoothly from full (at that channel's
    own `low_percentile` darkest value) to zero (at `fade_to`), so values
    at or above `fade_to` are left completely untouched.

    Root-cause fix for a specific, common camera/JPEG artifact: a channel
    (often R) that doesn't fully reach 0 in shadows even though the scene
    there is genuinely near-black -- e.g. one photo's shadows measured
    ~(101, 27, 17) on average, and the whole image's low-percentile R floor
    sits around 50-60 while G/B's sits near 0. Fed into nearest-color
    quantization against a palette with no gray tones, that R floor alone
    is enough for a shadow to be closer to RED than to BLACK.

    A naive full-range levels stretch (map black_point->0, 255->255) also
    pulls down every OTHER value below ~255, since its slope is close to
    1 -- it quietly darkens genuinely bright/saturated colors too (e.g. a
    vividly red subject), not just the shadow it was meant to fix. A hard
    knee (identity above a cutoff, full subtraction below it) fixes the
    highlight/midtone case but then can't apply enough correction near
    the actual shadow value without the cutoff creeping back up close to
    255. Fading the *amount subtracted* linearly from `black_point` (full
    subtraction) to `fade_to` (zero) solves both at once: it still fully
    zeroes the true floor, meaningfully corrects values fairly close to
    it (where real shadows with a channel floor actually sit), and leaves
    `fade_to` and above completely alone.
    """
    img = img.convert("RGB")
    width, height = img.size
    total = width * height
    hist = img.histogram()  # 256 R bins, then 256 G bins, then 256 B bins
    cutoff = total * low_percentile / 100.0

    bands = img.split()
    new_bands = []
    for ch in range(3):
        channel_hist = hist[ch * 256:(ch + 1) * 256]
        cumulative = 0
        black_point = 0
        for v in range(256):
            cumulative += channel_hist[v]
            if cumulative >= cutoff:
                black_point = v
                break
        if black_point > 0 and black_point < fade_to:
            span = fade_to - black_point
            lut = []
            for v in range(256):
                factor = max(0.0, 1.0 - (v - black_point) / span)
                lut.append(max(0, min(255, round(v - black_point * factor))))
        else:
            lut = list(range(256))
        new_bands.append(bands[ch].point(lut))
    return Image.merge("RGB", new_bands)


def _srgb_to_linear(c: float) -> float:
    c = c / 255.0
    if c < 0.0:
        c = 0.0
    elif c > 1.0:
        c = 1.0
    return c / 12.92 if c <= 0.04045 else ((c + 0.055) / 1.055) ** 2.4


def _linear_rgb_to_xyz(r: float, g: float, b: float) -> Tuple[float, float, float]:
    """sRGB primaries -> CIE XYZ (D65), given already-LINEAR-light r/g/b
    (see _srgb_to_linear) -- the matrix step of _rgb_to_lab, split out so
    callers that already have linear RGB (e.g. a linear-light blend of two
    palette colors, see nearest_color_quantize) can skip straight to it
    instead of converting back to sRGB first just to have this function
    convert it again."""
    x = r * 0.4124564 + g * 0.3575761 + b * 0.1804375
    y = r * 0.2126729 + g * 0.7151522 + b * 0.0721750
    z = r * 0.0193339 + g * 0.1191920 + b * 0.9503041
    return x, y, z


def _xyz_to_lab(x: float, y: float, z: float) -> Tuple[float, float, float]:
    """CIE XYZ (D65) -> CIELAB -- the nonlinear step of _rgb_to_lab, split
    out for the same reason as _linear_rgb_to_xyz."""
    xn, yn, zn = 0.95047, 1.0, 1.08883

    def f(t: float) -> float:
        d = 6.0 / 29.0
        return t ** (1.0 / 3.0) if t > d ** 3 else t / (3 * d * d) + 4.0 / 29.0

    fx, fy, fz = f(x / xn), f(y / yn), f(z / zn)
    L = 116.0 * fy - 16.0
    a = 500.0 * (fx - fy)
    b_ = 200.0 * (fy - fz)
    return L, a, b_


def _rgb_to_lab(r: float, g: float, b: float) -> Tuple[float, float, float]:
    """Converts sRGB (0-255 per channel, D65 white point) to CIELAB.

    Used instead of plain RGB distance for nearest-color matching: CIELAB is
    designed so that Euclidean distance in it tracks *perceived* color
    difference far better than raw RGB does. Concretely, this fixes (with no
    extra per-pixel heuristics) a real-world case this module previously
    needed a separate `normalize_black_point` hack for: a dark, warm-cast
    "shadow" pixel measured at RGB (101, 27, 17) is closer to RED/ORANGE
    than to BLACK by plain RGB distance, but closer to BLACK by CIELAB --
    matching how a human actually perceives that pixel (as a near-black
    shadow, not as a colored object). r/g/b are clamped to [0, 255] first
    since error-diffusion can push values outside that range.
    """
    r, g, b = _srgb_to_linear(r), _srgb_to_linear(g), _srgb_to_linear(b)
    return _xyz_to_lab(*_linear_rgb_to_xyz(r, g, b))


def _linear_to_srgb(c: float) -> float:
    if c < 0.0:
        c = 0.0
    elif c > 1.0:
        c = 1.0
    return 12.92 * c if c <= 0.0031308 else 1.055 * (c ** (1.0 / 2.4)) - 0.055


def _lab_to_rgb(L: float, a: float, b_: float) -> RGB:
    """Inverse of _rgb_to_lab: CIELAB back to sRGB (0-255 per channel),
    clamped to a valid color. Used by boost_saturation to convert a
    chroma-scaled Lab value back to RGB for dithering/output."""
    fy = (L + 16.0) / 116.0
    fx = fy + a / 500.0
    fz = fy - b_ / 200.0
    d = 6.0 / 29.0

    def finv(t: float) -> float:
        return t ** 3 if t > d else 3 * d * d * (t - 4.0 / 29.0)

    xn, yn, zn = 0.95047, 1.0, 1.08883
    x = xn * finv(fx)
    y = yn * finv(fy)
    z = zn * finv(fz)

    r = x * 3.2404542 + y * (-1.5371385) + z * (-0.4985314)
    g = x * (-0.9692660) + y * 1.8760108 + z * 0.0415560
    b2 = x * 0.0556434 + y * (-0.2040259) + z * 1.0572252

    r, g, b2 = _linear_to_srgb(r), _linear_to_srgb(g), _linear_to_srgb(b2)
    return (round(r * 255.0), round(g * 255.0), round(b2 * 255.0))


def boost_saturation(img: Image.Image, factor: float) -> Image.Image:
    """Scales each pixel's CIELAB chroma (a,b) by `factor`, leaving
    lightness (L) unchanged, then converts back to RGB.

    This palette's saturated colors (CYAN, BLUE, ...) all sit far out in
    chroma compared to most real-world "pale" colors (e.g. a sky-blue
    building wall measured with Lab chroma ~21, versus this palette's
    CYAN at chroma ~50) -- nearest-color matching in plain CIELAB then
    prefers WHITE/BLACK over the intended hue for anything not already
    quite saturated, making such areas look washed-out or oddly tinted
    (e.g. a muted green cast from mixing in DARK_GREEN) instead of a
    clean, if pale, version of their real color. Boosting chroma before
    quantization pushes those pixels decisively toward their actual hue.
    `factor` > 1 boosts, 1.0 is a no-op. This is a blunt, global tool: it
    boosts EVERY pixel's saturation equally, including midtones that were
    already matching correctly, so a large factor can oversaturate those
    -- tune by comparing rendered output, not just the one color you're
    trying to fix.
    """
    if factor == 1.0:
        return img
    img = img.convert("RGB")
    width, height = img.size
    pixels = img.load()
    out = Image.new("RGB", (width, height))
    out_pixels = out.load()
    for y in range(height):
        for x in range(width):
            r, g, b = pixels[x, y]
            L, a, b_ = _rgb_to_lab(r, g, b)
            out_pixels[x, y] = _lab_to_rgb(L, a * factor, b_ * factor)
    return out


# Weight on the chroma (a,b) terms relative to lightness (L) in
# _nearest_lab_index's distance. 1.0 would be plain CIELAB Euclidean
# distance; this is raised slightly above that to counteract a specific
# quirk of this palette: DARK_GREEN(0,64,0)'s Lab value is (22.5,-32.0,30.1)
# -- a very dark RGB green lands at a *medium* CIELAB lightness with a
# yellow-leaning chroma, not nearly as dark as its RGB suggests. That
# medium lightness makes it a false attractor for medium-dark, low-chroma
# pixels (e.g. a dim teal/gray wall measured at RGB (97,122,117)) whose
# actual hue doesn't resemble green at all -- plain Lab distance picked
# DARK_GREEN for that pixel purely because its lightness happened to be
# closer, giving the rendered result an unwanted green/matcha tint.
# Weighting chroma higher makes the hue mismatch matter more than the
# lightness coincidence, so pixels like that fall back to BLACK/WHITE
# instead -- verified not to disturb the other known-good cases (shadow
# color casts still resolve to BLACK; desaturated midtones still resolve
# to WHITE).
LAB_CHROMA_WEIGHT = 1.5

# Minimum single-color match distance (in the same units as LAB_CHROMA_WEIGHT
# distances above) before _nearest_lab_index_with_blend even looks at 2-color
# blends. Keeps already-good single-color matches (clean sky, clean black
# shadow, ...) from being speckled by a blend that's only infinitesimally
# "better" by this metric. See that function's docstring for how this was
# picked (measured ~150-240 for real sky pixels, ~1600+ for the turquoise
# wall blends were built to address).
#
# Raised from 1500 after _build_blend_pairs started excluding achromatic
# (WHITE/BLACK) pairs below: with WHITE no longer available as a blend
# partner, pixels near a yellow/red banner whose Stucki-accumulated error
# wandered past the old, lower gate (measured ~2300-2600 for real
# dull-gold/orange banner pixels, versus ~3000+ for the turquoise wall)
# got forced into an actually-disruptive chromatic blend (e.g.
# YELLOW+BLUE) instead of just being left as a clean single color --
# visible as blue speckling inside what should be a solid yellow/red
# band. Raising the gate keeps those borderline-but-fine single matches
# out of blending entirely, while still catching the turquoise-wall case
# this was built for.
MIN_SINGLE_DIST_FOR_BLEND = 2500.0


def _lab_dist2(lab1: Tuple[float, float, float], lab2: Tuple[float, float, float]) -> float:
    dl = lab1[0] - lab2[0]
    da = lab1[1] - lab2[1]
    db = lab1[2] - lab2[2]
    return dl * dl + LAB_CHROMA_WEIGHT * (da * da + db * db)


def _nearest_lab_index(lab: Tuple[float, float, float],
                        palette_lab: Sequence[Tuple[float, float, float]]) -> int:
    best_index = 0
    best_dist = None
    for i, plab in enumerate(palette_lab):
        dist = _lab_dist2(lab, plab)
        if best_dist is None or dist < best_dist:
            best_dist = dist
            best_index = i
    return best_index


def _rgb_blend(colors_and_weights: Sequence[Tuple[RGB, float]]) -> Tuple[float, float, float]:
    """Weighted average of several sRGB colors, done in LINEAR light (not in
    sRGB's gamma-encoded 0-255 numbers, and not in CIELAB).

    Two interleaved ink dots mix the way light physically does: the eye
    integrates the actual light each dot reflects, which adds linearly, not
    the gamma-encoded sRGB numbers or their CIELAB coordinates. Averaging
    in CIELAB instead (an earlier version of this code did) gave visibly
    wrong answers for colors of very different lightness -- e.g. it rated
    a touch of YELLOW (L=97) as a better 3rd "softening" ingredient than
    WHITE (L=100) for a BLUE+GREEN turquoise blend, which makes no sense
    optically; blending in linear light fixes this.
    """
    r = g = b = 0.0
    for (cr, cg, cb), w in colors_and_weights:
        r += w * _srgb_to_linear(cr)
        g += w * _srgb_to_linear(cg)
        b += w * _srgb_to_linear(cb)
    return (_linear_to_srgb(r) * 255.0, _linear_to_srgb(g) * 255.0, _linear_to_srgb(b) * 255.0)


# A palette color counts as "achromatic" (BLACK, WHITE, or any gray) when
# its CIELAB chroma sqrt(a^2+b^2) is at or below this. _build_blend_pairs
# never pairs two achromatic colors together, nor an achromatic color with
# a chromatic one -- see its docstring for why.
_ACHROMATIC_CHROMA_MAX = 10.0

# A palette color counts as "high-lightness" when its CIELAB lightness is
# at or above this -- in practice this only ever matches YELLOW (L~97,
# essentially as bright as WHITE's L=100) among real Spectra6 inks.
# Blending ANY color with a high-lightness one produces a medium-bright
# result (L in the 50s-70s) that coincides with an extremely common
# lightness band in real photos (midtones, highlights, skin tones, ...),
# so such a pair can "win" for plenty of pixels that were never a genuine
# palette-gap case at all -- e.g. a RED graphic's Stucki-accumulated error
# drifting to a middling brownish tone once got decisively "won" by
# YELLOW+BLUE's midpoint, visibly diluting what should have been a clean,
# saturated RED area. See _is_warm_hue below for why this doesn't exclude
# a high-lightness color from blending altogether, only from blending with
# a COOL-hued partner.
_HIGH_LIGHTNESS_EXCLUDE_MIN = 90.0

# A "warm" (red-orange-yellow family) CIELAB hue angle range, used only to
# decide whether a HIGH-LIGHTNESS color (see above) may still pair with
# another color -- see _is_warm_hue.
_WARM_HUE_ANGLE_MIN_DEG = -30.0
_WARM_HUE_ANGLE_MAX_DEG = 110.0


def _is_warm_hue(lab: Tuple[float, float, float]) -> bool:
    """True if `lab`'s CIELAB hue angle falls in the warm (red-orange-
    yellow) range -- see _WARM_HUE_ANGLE_MIN_DEG/_MAX_DEG.

    Used to allow a high-lightness color (YELLOW) to still pair with
    another WARM color (RED/ORANGE) -- a genuine palette gap in every
    Spectra6 palette this module ships (none has a dedicated brown/tan/
    gold ink, only a near-white yellow and a dark, fairly saturated red) --
    while continuing to exclude it from pairing with a COOL-hued color
    (BLUE/CYAN/GREEN), which is the combination that caused the spurious
    "generic midtone" wins described in _HIGH_LIGHTNESS_EXCLUDE_MIN's
    comment. Measured hue angles for this module's two palettes: RED
    ~39°, ORANGE ~41°, YELLOW ~103° (all inside this range) vs. GREEN
    ~138-142°, DARK_GREEN ~151°, CYAN ~241°, BLUE ~300° (all outside it).
    """
    angle = math.degrees(math.atan2(lab[2], lab[1]))
    return _WARM_HUE_ANGLE_MIN_DEG <= angle <= _WARM_HUE_ANGLE_MAX_DEG


def _build_blend_pairs(palette: Sequence[RGB]
                        ) -> List[Tuple[int, int, Tuple[float, float, float]]]:
    """All (i, j, midpoint_lab) pairs of distinct, CHROMATIC (non-achromatic)
    palette entries, i<j, with midpoint_lab the CIELAB value of a 50/50
    optical (linear-light) mix of colors i and j -- see _rgb_blend.

    Excludes any pair involving an achromatic color (BLACK, WHITE, or any
    gray): the final per-pixel choice in _nearest_lab_index_with_blend
    picks whichever pair member is individually closest to the target, and
    an achromatic color is often individually closer to almost ANY target
    than a chromatic color is (that's exactly what made it the single-best
    match to begin with, or close to it) -- so a pair like WHITE+GREEN
    numerically looks like a good blend candidate (its midpoint can land
    near a pale, blue-green target), but the per-pixel choice then picks
    WHITE for nearly every pixel anyway, and GREEN barely appears: the
    blend's intended color never actually shows up in the output. Only
    pairing two chromatic colors (e.g. BLUE+GREEN) avoids this, since
    neither then has an overwhelming individual-distance advantage over
    the other for most targets that fall between their hues.

    Also excludes a pair where one member is high-lightness (YELLOW) and
    the other is COOL-hued -- see _is_warm_hue -- while still allowing a
    high-lightness/warm pair (YELLOW+RED) through.
    """
    palette_lab = [_rgb_to_lab(*c) for c in palette]
    chromatic = [(pl[1] * pl[1] + pl[2] * pl[2]) ** 0.5 > _ACHROMATIC_CHROMA_MAX
                 for pl in palette_lab]
    high_lightness = [pl[0] >= _HIGH_LIGHTNESS_EXCLUDE_MIN for pl in palette_lab]
    warm = [_is_warm_hue(pl) for pl in palette_lab]
    pairs = []
    n = len(palette)
    for i in range(n):
        if not chromatic[i]:
            continue
        for j in range(i + 1, n):
            if not chromatic[j]:
                continue
            if (high_lightness[i] or high_lightness[j]) and not (warm[i] and warm[j]):
                continue
            mix_rgb = _rgb_blend([(palette[i], 0.5), (palette[j], 0.5)])
            pairs.append((i, j, _rgb_to_lab(*mix_rgb)))
    return pairs


# Weight presets tried for a 3-color blend built from a winning 2-color
# pair (i, j) plus a third "softening" color k: (weight_i, weight_j,
# weight_k). All give i and j most of the weight (so the pair's own color
# match is barely disturbed) while letting k's weight vary -- adding even
# a modest amount of a third color can noticeably improve the match over
# the plain 50/50 pair, and -- just as importantly for how the dithered
# result actually looks -- gives per-pixel error diffusion a third,
# usually much less contrasty, color to interleave in among the pair's
# two (often strongly contrasting, e.g. pure BLUE next to pure GREEN)
# dots, softening what would otherwise look like a harsh, "grainy"
# two-color speckle.
_TRIPLE_WEIGHT_VARIANTS: Tuple[Tuple[float, float, float], ...] = (
    (0.45, 0.45, 0.10),
    (0.40, 0.40, 0.20),
    (0.35, 0.35, 0.30),
)


# A blend candidate (pair or triple) only overrides the current best match
# when its distance is no more than this fraction of it -- i.e. it must be
# a clear, decisive win, not just an infinitesimally closer fit.
#
# Without this, a pixel that's genuinely just dithering noise (e.g. Stucki
# error has pushed a RED swirl pixel to a middling brownish tone with no
# single color scoring under MIN_SINGLE_DIST_FOR_BLEND) can still get
# "won" by some unrelated pair (e.g. YELLOW+BLUE) whose midpoint happens
# to land a hair closer by sheer coincidence, and then have the 3-color
# refinement step pick a 3rd color (e.g. ORANGE) that's individually
# closer still -- overfitting a one-off exotic blend to a point that was
# never a genuine palette gap in the first place. The real palette-gap
# case this machinery exists for (e.g. a turquoise wall) wins its pair by
# a wide margin (its single-best distance to WHITE vs. the BLUE+GREEN
# pair's midpoint differs by multiples, not a few percent), so a decisive
# margin like this only screens out the marginal, spurious wins while
# leaving genuine gap colors untouched.
_BLEND_IMPROVEMENT_RATIO = 0.8


def _nearest_lab_index_with_blend(lab: Tuple[float, float, float],
                                   palette: Sequence[RGB],
                                   palette_lab: Sequence[Tuple[float, float, float]],
                                   palette_xyz: Sequence[Tuple[float, float, float]],
                                   blend_pairs: Sequence[Tuple[int, int, Tuple[float, float, float]]],
                                   min_single_dist_for_blend: float = MIN_SINGLE_DIST_FOR_BLEND
                                   ) -> int:
    """Like _nearest_lab_index, but also considers 2- and 3-color optical
    (linear-light) mixes of palette colors as candidate "virtual" colors.

    This palette's actual colors can sit far from a target hue in every
    direction individually, while still having two (or three) colors whose
    mix lands right next to it -- e.g. a sky-blue/turquoise wall is far
    from every single color in the 7.3inch 6-color palette (even BLUE
    itself), yet BLUE and GREEN's midpoint lands far closer to it than
    WHITE, the best single-color match. Once a winning blend (2 or 3
    colors) is found, this picks whichever of its constituent colors is
    individually closest to `lab` and returns that -- normal Stucki error
    diffusion then naturally interleaves the others into neighboring
    pixels (since that error carries forward exactly like any other
    quantization error), so they dither together in roughly the right
    ratio to reproduce the blend, without requiring any change to the
    error-propagation logic itself.

    The 3-color step only runs once a 2-color pair has already won (see
    _TRIPLE_WEIGHT_VARIANTS): it tries adding each other palette color to
    that pair at a few preset weightings, keeping this a cheap, targeted
    refinement rather than an exhaustive search over every triple for
    every pixel. `palette_xyz` (each palette color's precomputed CIE XYZ,
    see _linear_rgb_to_xyz) lets that refinement get a triple's mixed
    Lab value as a plain weighted sum of 3 already-converted XYZ values
    instead of re-deriving linear RGB -> XYZ from the 3 raw palette colors
    on every (triple, weighting) combination -- same result, since XYZ is
    linear in RGB, just without repeating that conversion every time.

    Blends are only even considered when the best SINGLE color is already
    a poor match (`best_dist > MIN_SINGLE_DIST_FOR_BLEND`). Without this
    gate, a pixel that's already matching its single best color very
    well -- e.g. sky that's genuinely almost white, but picks up a faint
    trace of chroma from JPEG noise or boost_saturation -- can still have
    *some* blend edge it out by a tiny margin, speckling a clean area
    with unwanted BLUE/GREEN dots for no visible benefit. Verified: real
    sky pixels after the full pipeline measured single-match distances of
    150-240, versus 1600+ for the turquoise wall this was built for.
    """
    best_index = _nearest_lab_index(lab, palette_lab)
    best_dist = _lab_dist2(lab, palette_lab[best_index])

    if best_dist <= min_single_dist_for_blend:
        return best_index

    winning_pair = None
    for i, j, mid_lab in blend_pairs:
        dist = _lab_dist2(lab, mid_lab)
        if dist < best_dist * _BLEND_IMPROVEMENT_RATIO:
            best_dist = dist
            winning_pair = (i, j)

    if winning_pair is None:
        return best_index

    pi, pj = winning_pair
    candidates = [pi, pj]

    # Same "a high-lightness color (YELLOW) may only appear alongside warm
    # partners" rule as _build_blend_pairs, extended from pairs to this
    # triple: if ANY of the three members (pi, pj, or a candidate k) is
    # high-lightness, ALL three must be warm, or k is rejected.
    pi_hl = palette_lab[pi][0] >= _HIGH_LIGHTNESS_EXCLUDE_MIN
    pj_hl = palette_lab[pj][0] >= _HIGH_LIGHTNESS_EXCLUDE_MIN
    pi_warm = _is_warm_hue(palette_lab[pi])
    pj_warm = _is_warm_hue(palette_lab[pj])

    n = len(palette)
    for k in range(n):
        if k == pi or k == pj:
            continue
        pl = palette_lab[k]
        if (pl[1] * pl[1] + pl[2] * pl[2]) ** 0.5 <= _ACHROMATIC_CHROMA_MAX:
            continue  # achromatic -- excluded, same reason as _build_blend_pairs
        k_hl = pl[0] >= _HIGH_LIGHTNESS_EXCLUDE_MIN
        if (pi_hl or pj_hl or k_hl) and not (pi_warm and pj_warm and _is_warm_hue(pl)):
            continue  # a high-lightness member alongside a cool one -- excluded, same reason as _build_blend_pairs
        xi, yi, zi = palette_xyz[pi]
        xj, yj, zj = palette_xyz[pj]
        xk, yk, zk = palette_xyz[k]
        for wi, wj, wk in _TRIPLE_WEIGHT_VARIANTS:
            mix_xyz = (xi * wi + xj * wj + xk * wk,
                       yi * wi + yj * wj + yk * wk,
                       zi * wi + zj * wj + zk * wk)
            mix_lab = _xyz_to_lab(*mix_xyz)
            dist = _lab_dist2(lab, mix_lab)
            if dist < best_dist * _BLEND_IMPROVEMENT_RATIO:
                best_dist = dist
                candidates = [pi, pj, k]

    best_index = candidates[0]
    best_candidate_dist = _lab_dist2(lab, palette_lab[best_index])
    for idx in candidates[1:]:
        d = _lab_dist2(lab, palette_lab[idx])
        if d < best_candidate_dist:
            best_candidate_dist = d
            best_index = idx

    return best_index


# Default thresholds for is_flat_color_image: a real photo (even a very
# clean/smooth one) almost always has unique colors well over this
# fraction of its total pixel count, because camera sensor noise, JPEG
# compression blockiness, and smooth gradients all generate huge numbers
# of distinct colors; a flat-color graphic (a logo, a UI mockup, vector
# art flattened to a bitmap) has only as many colors as it has intentional
# fills, typically a few dozen to a few hundred, plus a modest number more
# from anti-aliased edges. Measured on this project's own test images:
# a 1600x1200 photo had 102990-208411 unique colors (5.4-10.9% of its
# 1.92M pixels); a 1600x1200 flat-color logo graphic had 6021 (0.31%) --
# a ~20x gap, so this threshold has wide margin either way.
FLAT_COLOR_MAX_UNIQUE_FRACTION = 0.02

# A second, independent signal, required alongside the one above: not just
# "few unique colors relative to pixel count", but "a small handful of
# colors cover almost the whole image" (the top FLAT_COLOR_TOP_N most
# common colors' combined share of all pixels is at least this). Needed
# because the unique-fraction check alone has a blind spot for a large,
# high-resolution photo with big smooth/plain regions (e.g. a studio
# product shot's plain backdrop): its sheer pixel count (a 4032x3024
# photo has >12M pixels) can push the unique-color FRACTION below
# FLAT_COLOR_MAX_UNIQUE_FRACTION even though the image is obviously a
# photo, not flat art -- measured on one such real test photo: 96512
# unique colors over 12.19M pixels (0.79%, under the 2% gate) yet its top
# 32 colors covered only 25.5% of all pixels, nothing like flat art's
# extreme concentration. True flat-color art, by contrast, is dominated by
# a tiny number of large, solid fills: this project's own flat-color test
# logo's top 32 colors covered 95.5% of all pixels, versus 13.6-25.5% for
# two real test photos (one deliberately smooth/plain-background) and
# under 0.3% for a detailed painterly one. 0.5 sits with wide margin on
# both sides of that gap.
FLAT_COLOR_TOP_N = 32
FLAT_COLOR_MIN_TOP_N_COVERAGE = 0.5


def is_flat_color_image(img: Image.Image,
                         max_unique_fraction: float = FLAT_COLOR_MAX_UNIQUE_FRACTION,
                         top_n: int = FLAT_COLOR_TOP_N,
                         min_top_n_coverage: float = FLAT_COLOR_MIN_TOP_N_COVERAGE) -> bool:
    """True if `img` looks like flat-color art (a logo, vector graphic, UI
    mockup, ...) rather than a photo, based on how few unique colors it
    has relative to its pixel count, AND on how much of the image a
    handful of the most common colors cover -- see FLAT_COLOR_MAX_UNIQUE_
    FRACTION's and FLAT_COLOR_MIN_TOP_N_COVERAGE's comments for why each
    is a reliable, cheap signal, and why BOTH are required (either one
    alone has a blind spot the other one covers).

    Useful because Stucki error diffusion (stucki_dither_quantize) assumes
    the source has enough natural variation to keep its per-pixel
    quantization error from compounding unboundedly; a large, perfectly
    flat source region has nothing to counteract that, so the same small
    residual keeps growing in one direction until it flips the decision
    to a wrong color, then resets and repeats -- visible as speckled
    "blotches" inside what should be one solid fill (and, depending on
    exactly how close that fill color sits to a second palette color, can
    instead settle into a stable, equally wrong, regular checkerboard).
    Flat-color source images should use nearest_color_quantize (no
    dithering at all) instead, which maps each fill to one single,
    stable, clean palette color -- the same choice Stucki would make on
    average for that pixel, just without ever being wrong about where
    that average should land.
    """
    img = img.convert("RGB")
    width, height = img.size
    total = width * height
    colors = img.getcolors(maxcolors=total)
    if colors is None:
        return False  # more unique colors than max_unique_fraction could ever allow anyway
    if len(colors) > total * max_unique_fraction:
        return False
    colors.sort(key=lambda c: -c[0])
    top_n_coverage = sum(count for count, _ in colors[:top_n]) / total
    return top_n_coverage >= min_top_n_coverage


# A SOURCE pixel (not a palette color -- contrast with _ACHROMATIC_CHROMA_MAX)
# counts as "clearly colored" for nearest_color_quantize's achromatic-
# exclusion rule when its own CIELAB chroma is above this. See that
# function's docstring for why.
_SOURCE_CHROMA_EXCLUDE_ACHROMATIC_MIN = 15.0

# 4x4 Bayer ordered-dither matrix (see nearest_color_quantize's
# _bayer_threshold) -- the classic recursive construction, values 0..15
# arranged so that thresholding at any fraction N/16 lights up pixels as
# evenly spread out as possible (unlike a naive row-major 0..15 fill).
# Public, well-known pattern (Bayer 1973) -- same public-domain status as
# the Stucki kernel this module already reimplements; not from E Ink.
_BAYER_4X4: Tuple[Tuple[int, ...], ...] = (
    (0, 8, 2, 10),
    (12, 4, 14, 6),
    (3, 11, 1, 9),
    (15, 7, 13, 5),
)


def _bayer_threshold(x: int, y: int) -> float:
    """Returns this pixel's ordered-dither threshold in (0, 1), from the
    4x4 Bayer matrix tiled across the image. A pixel "lights up" (picks
    the higher of two candidate colors) when its mix ratio exceeds this."""
    return (_BAYER_4X4[y % 4][x % 4] + 0.5) / 16.0


# Gates for nearest_color_quantize's 2-color ordered dithering -- see its
# docstring. A pair's mix only replaces a solid single-color match when
# it's a DECISIVE improvement (not just marginally closer -- same spirit
# as _BLEND_IMPROVEMENT_RATIO elsewhere in this module). 0.55 (rather
# than a rounder 0.5) was needed to let a real case through: this
# project's own test logo's gold fill (253,184,75), measured against this
# project's 6-color palette, sits between YELLOW and RED close enough
# that a YELLOW+RED dither is a genuinely more accurate (more orange)
# reproduction, but that pair's fitted distance (1915.7) landed just
# barely on the wrong side of a plain 0.5 cutoff against the solid
# YELLOW-alone distance (3816.2, 0.5x = 1908.1) -- verified up to 0.6
# this doesn't reopen any of the spurious cross-hue/near-degenerate
# matches the other gates here and in all_pairs exist to prevent (0.65
# does, e.g. a solid green swatch starts picking up BLUE).
_PAIR_BLEND_IMPROVEMENT_RATIO = 0.55

# A pair's fitted mix ratio must land at least this far from either pure
# endpoint to count as a real 2-color blend -- otherwise it's simply
# (within rounding) one of the two solid colors already considered above.
# Needs to be a fairly wide margin, not just "not literally 0 or 1": an
# achromatic+chromatic pair (e.g. WHITE+BLUE) can fit a solidly-blue
# target at a ratio like 0.91 (91% BLUE) *decisively* better than solid
# BLUE alone purely by least-squares overfitting a tiny 3-channel
# residual -- mathematically a real improvement, but a 9%-density fleck
# of WHITE dots in an otherwise-solid blue fill is visual noise for a
# fill that was already a perfectly good, clean solid match, not a
# genuine pale tint. 0.15 was verified to exclude that spurious case
# (and a similar one for this project's own test logo's gold fill, see
# tools/sdk/2_org.png) while still keeping the real tint/shade cases
# this was built for (measured ratios ~0.37-0.63).
_PAIR_BLEND_MIN_RATIO_MARGIN = 0.15

# Below this source-pixel CIELAB chroma, the 2-color blend search is
# skipped entirely (the pixel is itself already neutral/gray, not a tint
# or shade of some hue) -- see nearest_color_quantize's comment on this
# gate.
_PAIR_BLEND_MIN_SOURCE_CHROMA = 5.0


def nearest_color_quantize(img: Image.Image, palette: Sequence[RGB]) -> List[int]:
    """Quantizes an RGB image to `palette` with nearest-color matching in
    CIELAB space (see _rgb_to_lab), no error diffusion at all (i.e. no
    dithering).

    Plain CIELAB already agrees with human judgement for most flat-color
    fills (verified against several swatches sampled from this project's
    own flat-color test image, tools/sdk/2_org.png: a clear green, orange,
    yellow, and near-black all matched the same color a person would
    pick). The one case it gets wrong: this project's palettes measure
    each ink's REAL, much-less-saturated-than-sRGB-primaries appearance
    (see convert_image_10inch_stucki.py's PALETTE comment), so e.g. the
    7.3inch 6-color palette's BLUE is a dark, violet-leaning (0,28,138) --
    CIELAB's heavily-compressed lightness axis then makes a plain, medium-
    bright sky blue like (46,108,158) measure as *closer to BLACK* than to
    that BLUE (BLACK's zero chroma outweighs BLUE's large lightness/hue
    mismatch), visibly turning an obviously blue vector-art fill solid
    black -- the same failure mode _build_blend_pairs documents for why it
    excludes achromatic colors from blend pairs (an achromatic color is
    often the nearest single match to almost anything, drowning out a
    clearly-better-suited chromatic one).

    The fix mirrors that one: a source pixel with real chroma of its own
    (`_SOURCE_CHROMA_EXCLUDE_ACHROMATIC_MIN`) is obviously a colored fill,
    not a neutral one, as drawn -- so BLACK/WHITE are excluded from
    candidacy for it entirely, same as a near-neutral source pixel (e.g.
    this image's (35,34,34) dark gray shape, chroma 0.5) keeps them and
    matches BLACK correctly. This was verified to fix the BLUE swatch
    above without changing any of this project's other known-good cases:
    switching to plain RGB distance instead (an earlier version of this
    function) also fixed BLUE, but broke two *other* already-correct
    matches in the 10inch/9-color palette -- a near-black gray mismatching
    to DARK_GREEN, and a teal/green fill mismatching to CYAN -- because
    plain RGB distance has no equivalent to CIELAB's chroma-weighted hue
    discrimination (see LAB_CHROMA_WEIGHT's comment) that was already
    getting those two right.

    A single nearest-ink match, however, can only ever be one of this
    palette's few fully-saturated inks or WHITE/BLACK -- a fill that's
    genuinely BETWEEN two of them (a pale tint lighter than any ink, a
    shade darker than any ink, or an intermediate hue this palette simply
    doesn't have an ink for, e.g. gold/orange between this 6-color
    palette's YELLOW and RED) has nothing to match except whichever single
    ink happens to be nearest, which can visibly misrepresent it (an
    orange-gold drop-shadow this project's own test logo (tools/sdk/
    2_org.png) measured at e.g. (206,150,61) -- a DARKENED version of its
    gold fill, not a tint of anything -- matched solid RED on its own,
    looking like a colored blotch rather than a shadow). Real print/
    e-paper halftoning solves this with an ordered (Bayer) dither between
    two inks, approximating any in-between color as a regular, fine
    pattern of alternating dots rather than a flat, wrong, solid wash --
    the same technique github.com/dandwhelan/esp32-spectra-e6-13inch's
    `ditherOrdered` uses (its README recommends "None" specifically for
    already-bold flat art, which is why this only engages when a pair's
    fitted mix is a clearly, decisively better match than the solid ink
    alone -- see _PAIR_BLEND_IMPROVEMENT_RATIO -- leaving an already-
    saturated fill like this project's own test logo's gold/teal/blue
    completely solid, unaffected, exactly as verified before this was
    added).

    Returns a flat list of palette indices, one per pixel, row-major (same
    pixel order as img.tobytes()).
    """
    width, height = img.size
    pixels = img.convert("RGB").load()
    palette_lab = [_rgb_to_lab(*c) for c in palette]
    chromatic_indices = [i for i, pl in enumerate(palette_lab)
                          if (pl[1] * pl[1] + pl[2] * pl[2]) ** 0.5 > _ACHROMATIC_CHROMA_MAX]
    achromatic_indices = [i for i in range(len(palette)) if i not in chromatic_indices]

    # Every unordered (achromatic, chromatic) pair -- a tint (WHITE+ink)
    # or shade (BLACK+ink) of any hue is always a legitimate thing to
    # blend toward -- plus every CHROMATIC-chromatic pair _build_blend_pairs
    # already allows (reusing its warm/cool hue filter here too, not just
    # a fresh "all pairs" list: an unfiltered chromatic-chromatic search
    # lets a cross-hue pair like YELLOW+BLUE fit some unrelated solidly-
    # blue or solidly-gold target decisively well by sheer least-squares
    # coincidence -- same false-attractor failure mode _build_blend_pairs
    # was already built to avoid for the Stucki/photo path, see its
    # docstring -- producing a nonsensical blue/yellow speckle in a fill
    # that was already a clean, correct solid match).
    n = len(palette)
    all_pairs = [(i, j) for i in achromatic_indices for j in chromatic_indices]
    all_pairs += [(min(i, j), max(i, j)) for i, j, _ in _build_blend_pairs(palette)]

    # Each palette color's LINEAR-light RGB and XYZ, computed once instead
    # of on every (pixel, candidate pair) combination below: the mix-ratio
    # solve and the resulting mix's Lab value below only ever need it for
    # the two (fixed, palette) endpoints, and XYZ is linear in RGB, so a
    # mix's XYZ is just the same (1-t)/t lerp of its two endpoints'
    # already-computed XYZ -- exactly equal to re-deriving it via
    # _rgb_blend + _linear_rgb_to_xyz from scratch, just without repeating
    # that matrix multiply every time.
    palette_linear = [tuple(_srgb_to_linear(c) for c in rgb) for rgb in palette]
    palette_xyz = [_linear_rgb_to_xyz(*lrgb) for lrgb in palette_linear]

    # Flat/no-dither art repeats a small number of unique colors across
    # huge areas (that's the whole premise of is_flat_color_image), and
    # unlike stucki_dither_quantize there's no accumulated per-pixel error
    # here to make each occurrence of the same source color different --
    # so the (expensive) decision below is cached on the exact source RGB
    # triple, turning an O(width*height) cost into O(unique colors). Only
    # the final Bayer-threshold pick (which also depends on this pixel's
    # x, y) stays outside the cached part.
    decision_cache: dict = {}

    indices = [0] * (width * height)
    for y in range(height):
        for x in range(width):
            rgb = pixels[x, y]
            cached = decision_cache.get(rgb)
            if cached is None:
                r, g, b = rgb
                lab = _rgb_to_lab(r, g, b)
                src_chroma = (lab[1] * lab[1] + lab[2] * lab[2]) ** 0.5
                if src_chroma > _SOURCE_CHROMA_EXCLUDE_ACHROMATIC_MIN:
                    best_index = None
                    best_dist = None
                    for i in chromatic_indices:
                        dist = _lab_dist2(lab, palette_lab[i])
                        if best_dist is None or dist < best_dist:
                            best_dist = dist
                            best_index = i
                else:
                    best_index = _nearest_lab_index(lab, palette_lab)
                    best_dist = _lab_dist2(lab, palette_lab[best_index])

                # 2-color blend check: try every (i, j) pair -- not just
                # pairs involving whichever solid color won above, since
                # e.g. a genuinely pale target often matches WHITE best as
                # a single color, which would never reach this check if it
                # only ever extended the solid winner -- and keep
                # whichever pair's optimal mix ratio lands closest to the
                # target.
                #
                # Skipped entirely when the source pixel itself is (near-)
                # achromatic (src_chroma gate, same threshold concept as
                # _SOURCE_CHROMA_EXCLUDE_ACHROMATIC_MIN): a mid-brightness
                # ink that happens to be fairly desaturated itself (e.g.
                # this palette's GREEN) can coincidentally land a
                # white-mix almost exactly on a neutral gray numerically
                # (measured: GREEN at a 44% mix landed within Lab distance
                # 31 of plain gray (200,200,200), closer than solid
                # WHITE's 376) -- but a dithered pattern of visibly
                # colored dots is not what a flat gray fill should look
                # like, numerically-close average or not, so a genuinely
                # neutral source must only ever compete among achromatic
                # candidates.
                best_pair = None
                best_pair_dist = None
                best_pair_ratio = None
                if src_chroma > _PAIR_BLEND_MIN_SOURCE_CHROMA:
                    rl, gl, bl = _srgb_to_linear(r), _srgb_to_linear(g), _srgb_to_linear(b)
                    for i, j in all_pairs:
                        ral, gal, bal = palette_linear[i]
                        rbl, gbl, bbl = palette_linear[j]
                        num = ((rl - ral) * (rbl - ral) + (gl - gal) * (gbl - gal)
                               + (bl - bal) * (bbl - bal))
                        den = ((rbl - ral) ** 2 + (gbl - gal) ** 2 + (bbl - bal) ** 2)
                        t = max(0.0, min(1.0, num / den if den > 0 else 0.0))
                        if (t <= _PAIR_BLEND_MIN_RATIO_MARGIN
                                or t >= 1.0 - _PAIR_BLEND_MIN_RATIO_MARGIN):
                            continue  # degenerates to one of the two solids already considered
                        xa, ya, za = palette_xyz[i]
                        xb, yb, zb = palette_xyz[j]
                        mixed_xyz = (xa + (xb - xa) * t, ya + (yb - ya) * t, za + (zb - za) * t)
                        mixed_dist = _lab_dist2(lab, _xyz_to_lab(*mixed_xyz))
                        if best_pair_dist is None or mixed_dist < best_pair_dist:
                            best_pair_dist = mixed_dist
                            best_pair = (i, j)
                            best_pair_ratio = t

                if (best_pair is not None
                        and best_pair_dist < best_dist * _PAIR_BLEND_IMPROVEMENT_RATIO):
                    cached = (None, best_pair[0], best_pair[1], best_pair_ratio)
                else:
                    cached = (best_index, None, None, None)
                decision_cache[rgb] = cached

            solid_index, pair_i, pair_j, pair_ratio = cached
            if pair_i is None:
                best_index = solid_index
            else:
                threshold = _bayer_threshold(x, y)
                best_index = pair_j if pair_ratio > threshold else pair_i

            indices[y * width + x] = best_index
    return indices


def stucki_dither_quantize(img: Image.Image, palette: Sequence[RGB],
                            diffusion_strength: float = 1.0,
                            min_single_dist_for_blend: float = MIN_SINGLE_DIST_FOR_BLEND
                            ) -> List[int]:
    """Quantizes an RGB image to `palette` using Stucki error diffusion with
    serpentine (boustrophedon) scanning.

    `palette[i]` is the RGB color for palette index i; the returned list
    gives, for each pixel (row-major, same order as img.tobytes()), the
    index into `palette` that pixel was quantized to.

    `diffusion_strength` scales how much of each pixel's quantization error
    gets propagated to its neighbors (1.0 = full Stucki weights, as
    published). Lower values (e.g. 0.7-0.85) propagate less error, trading
    some gradient/gradation fidelity for a less visibly "grainy"/blotchy
    dot pattern -- the same idea as ImageMagick's `dither:diffusion-amount`.

    `min_single_dist_for_blend` overrides the module-level
    MIN_SINGLE_DIST_FOR_BLEND -- see _nearest_lab_index_with_blend's
    docstring for what it gates. The default (2500) was tuned against the
    10inch/9-color palette, which already has a dedicated ORANGE ink; a
    palette without one (e.g. the 7.3inch/6-color palette's warm range is
    only RED and YELLOW) needs blending to kick in sooner to show visible
    tonal gradation across that range at all, instead of a wide swath of
    input brightness all collapsing to a single solid color -- see
    convert_image_7.3inch_stucki.py's own comment on its chosen value.
    """
    width, height = img.size
    pixels = img.convert("RGB").load()
    palette_lab = [_rgb_to_lab(*c) for c in palette]
    blend_pairs = _build_blend_pairs(palette)

    # Each palette color's CIE XYZ, precomputed once instead of re-deriving
    # it (sRGB -> linear -> XYZ) from the raw palette RGB on every 3-color
    # triple-refinement candidate -- see _nearest_lab_index_with_blend's
    # docstring on this parameter.
    palette_xyz = [_linear_rgb_to_xyz(*[_srgb_to_linear(c) for c in rgb]) for rgb in palette]

    # The 2-/3-color blend search in _nearest_lab_index_with_blend is
    # expensive (it tries every other palette color at several weightings
    # once a pair wins), and large smooth photo regions feed it huge
    # numbers of pixels whose error-accumulated Lab value is nearly
    # identical. Round each lookup to the nearest whole Lab unit and cache
    # the result -- lossless for the decision (a 9-color palette's typical
    # candidate distances are in the hundreds to thousands, so rounding
    # error of under 1 unit per channel cannot flip a comparison) and cuts
    # a 10-color 1600x1200 run from ~3m40s to a few seconds in practice.
    blend_cache: dict = {}

    def _cached_nearest_index(lab: Tuple[float, float, float]) -> int:
        key = (round(lab[0]), round(lab[1]), round(lab[2]))
        cached = blend_cache.get(key)
        if cached is not None:
            return cached
        result = _nearest_lab_index_with_blend(lab, palette, palette_lab, palette_xyz, blend_pairs,
                                                min_single_dist_for_blend)
        blend_cache[key] = result
        return result

    # Rolling error buffers for the current row and the next two rows
    # (Stucki's kernel reaches at most 2 rows ahead) -- avoids allocating
    # width*height*3 floats up front.
    err0_r = [0.0] * width
    err0_g = [0.0] * width
    err0_b = [0.0] * width
    err1_r = [0.0] * width
    err1_g = [0.0] * width
    err1_b = [0.0] * width
    err2_r = [0.0] * width
    err2_g = [0.0] * width
    err2_b = [0.0] * width

    indices = [0] * (width * height)

    for y in range(height):
        reverse = (y & 1) == 1
        x_order = range(width - 1, -1, -1) if reverse else range(width)
        x_step = -1 if reverse else 1

        for x in x_order:
            r0, g0, b0 = pixels[x, y]
            r = r0 + err0_r[x]
            g = g0 + err0_g[x]
            b = b0 + err0_b[x]

            idx = _cached_nearest_index(_rgb_to_lab(r, g, b))
            pr, pg, pb = palette[idx]
            indices[y * width + x] = idx

            er = r - pr
            eg = g - pg
            eb = b - pb

            for dx, dy, weight in STUCKI_KERNEL:
                nx = x + dx * x_step
                if not (0 <= nx < width):
                    continue
                factor = weight / STUCKI_DIVISOR * diffusion_strength
                if dy == 0:
                    err0_r[nx] += er * factor
                    err0_g[nx] += eg * factor
                    err0_b[nx] += eb * factor
                elif dy == 1:
                    err1_r[nx] += er * factor
                    err1_g[nx] += eg * factor
                    err1_b[nx] += eb * factor
                else:
                    err2_r[nx] += er * factor
                    err2_g[nx] += eg * factor
                    err2_b[nx] += eb * factor

        # Advance one row: row y+1's accumulated error becomes the new
        # "current row", row y+2's becomes the new "+1 row", and a fresh
        # zeroed buffer becomes the new "+2 row".
        err0_r, err1_r, err2_r = err1_r, err2_r, [0.0] * width
        err0_g, err1_g, err2_g = err1_g, err2_g, [0.0] * width
        err0_b, err1_b, err2_b = err1_b, err2_b, [0.0] * width

    return indices
