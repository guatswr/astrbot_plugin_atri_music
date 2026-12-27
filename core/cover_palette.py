"""Derive a per-card palette from a small local copy of the album cover."""

from colorsys import hls_to_rgb, rgb_to_hls
from dataclasses import dataclass

from PIL import Image, ImageColor


@dataclass(frozen=True)
class Palette:
    dark: bool = False
    paper: str = "#FBF7F1"
    ink: str = "#1B3237"
    muted: str = "#6D7E82"
    mast: str = "#CFDEDE"
    mast_line: str = "#BACCCC"
    mast_text: str = "#6D8488"
    hero: str = "#DDE8E7"
    title: str = "#1A3136"
    subtitle: str = "#3F5B60"
    track: str = "#B8C9C9"
    highlight: str = "#E66A4E"
    accent: str = "#E66A4E"
    beat: str = "#F1E6D6"
    beat_line: str = "#B5AEA2"
    rule: str = "#E6DDD0"
    instrument: str = "#F8DED0"
    instrument_text: str = "#923F2B"
    tag: str = "#DDE8E7"
    secondary: str = "#3F5B60"
    related: str = "#E7EFED"


CLASSIC = Palette()
SAMPLE_SIZE = 48


def _tone(hue: float, lightness: float, saturation: float) -> str:
    rgb = hls_to_rgb(hue % 1, lightness, saturation)
    return "#" + "".join(f"{round(channel * 255):02X}" for channel in rgb)


def _luminance(color: str) -> float:
    def linear(channel: int) -> float:
        value = channel / 255
        return value / 12.92 if value <= 0.04045 else ((value + 0.055) / 1.055) ** 2.4

    r, g, b = map(linear, ImageColor.getrgb(color))
    return 0.2126 * r + 0.7152 * g + 0.0722 * b


def _marker(color: str, background: str) -> str:
    """Keep small beat and chorus marks distinguishable from their backing."""
    bg = _luminance(background)
    hue, lightness, saturation = rgb_to_hls(*(v / 255 for v in ImageColor.getrgb(color)))
    for _ in range(12):
        low, high = sorted((bg, _luminance(color)))
        if (high + 0.05) >= 3 * (low + 0.05):
            break
        lightness = min(1, lightness + 0.04) if bg < 0.18 else max(0, lightness - 0.04)
        color = _tone(hue, lightness, saturation)
    return color


def _cover_colors(cover: Image.Image) -> tuple[float, float, float, bool]:
    """Vote by chroma and area, combining nearby hues across the red boundary."""
    sample = cover.resize((SAMPLE_SIZE, SAMPLE_SIZE), Image.Resampling.BOX)
    area = SAMPLE_SIZE ** 2
    bins = [0.0] * 24
    brightness = 0.0
    for count, rgb in sample.getcolors(area):
        r, g, b = (channel / 255 for channel in rgb)
        brightness += count * (0.213 * r + 0.715 * g + 0.072 * b)
        chroma = max(r, g, b) - min(r, g, b)
        if chroma < 0.055:
            continue
        hue = rgb_to_hls(r, g, b)[0] * len(bins)
        index = int(hue)
        weight = count * chroma
        bins[index] += weight * (1 - (hue - index))
        bins[(index + 1) % len(bins)] += weight * (hue - index)

    dark = brightness / area < 0.37
    strength = min(1.0, sum(bins) / (area * 0.12))
    if strength < 0.10:
        # Charcoal and silver for monochrome covers, with a warm print accent.
        return 0.61, 0.075, 0.0, dark

    scores = [2 * x + bins[i - 1] + bins[(i + 1) % len(bins)] for i, x in enumerate(bins)]
    primary = max(range(len(bins)), key=scores.__getitem__)
    distinct = [i for i in range(len(bins)) if 4 <= abs(i - primary) <= len(bins) - 4]
    accent = max(distinct, key=scores.__getitem__)
    hue = primary / len(bins)
    if scores[accent] >= scores[primary] * 0.18:
        return hue, accent / len(bins), strength, dark
    # Single-hue artwork gets a related accent, keeping yellows closer to amber.
    return hue, hue - 0.07 if hue < 0.55 else hue + 0.08, strength, dark


def cover_palette(cover: Image.Image) -> Palette:
    """Use a light reading surface even when the title band is dark."""
    hue, accent, strength, dark = _cover_colors(cover)
    saturation = 0.055 + 0.58 * strength

    def base(lightness: float, scale: float = 1.0) -> str:
        return _tone(hue, lightness, saturation * scale)

    def detail(lightness: float, scale: float = 1.0) -> str:
        return _tone(accent, lightness, (0.49 + 0.22 * strength) * scale)

    track = base(0.31 if dark else 0.745, 0.68)
    beat = detail(0.914, 0.82)
    return Palette(
        dark=dark,
        paper=base(0.978, 0.59), ink=base(0.157, 0.75), muted=base(0.325, 0.31),
        mast=base(0.14 if dark else 0.795, 0.9),
        mast_line=base(0.31 if dark else 0.70, 0.64),
        mast_text=base(0.80 if dark else 0.21, 0.55),
        hero=base(0.205 if dark else 0.86),
        title=base(0.98 if dark else 0.14),
        subtitle=base(0.86 if dark else 0.255, 0.59),
        track=track, highlight=_marker(detail(0.76 if dark else 0.365), track),
        accent=_marker(detail(0.395), beat), beat=beat,
        beat_line=detail(0.70, 0.53), rule=base(0.875, 0.48),
        instrument=detail(0.87), instrument_text=detail(0.22),
        tag=base(0.87), secondary=base(0.255, 0.54), related=base(0.916, 0.8),
    )
