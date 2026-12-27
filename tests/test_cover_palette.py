from concurrent.futures import ThreadPoolExecutor
from io import BytesIO

from PIL import Image, ImageColor

from core.cover_palette import _luminance, cover_palette
from core.song_info import SongInfo, parse_program_info
from core.song_poster import render_poster


def _png(image):
    data = BytesIO()
    image.save(data, "PNG")
    return data.getvalue()


def _contrast(a, b):
    low, high = sorted((_luminance(a), _luminance(b)))
    return (high + 0.05) / (low + 0.05)


def test_light_dark_and_monochrome_covers_keep_text_and_marks_readable():
    colors = ["black", "white", "#777777", "#121924", "#fbe1e4", "#667700"]
    colors.extend(f"hsl({h}, 85%, {l}%)" for h in range(0, 360, 15) for l in (18, 55, 80))
    for color in colors:
        p = cover_palette(Image.new("RGB", (64, 64), color))
        for bg, labels in (
            (p.mast, (p.mast_text, p.title)),
            (p.hero, (p.title, p.subtitle)),
            (p.beat, (p.ink, p.muted)),
            (p.paper, (p.ink, p.secondary, p.muted)),
            (p.related, (p.ink, p.secondary)),
            (p.instrument, (p.instrument_text,)),
            (p.tag, (p.secondary,)),
        ):
            assert all(_contrast(bg, text) >= 4.5 for text in labels), color
        assert _contrast(p.highlight, p.track) >= 3
        assert _contrast(p.accent, p.beat) >= 3


def test_white_border_and_small_accent_do_not_override_main_color():
    art = Image.new("RGB", (100, 100), "white")
    art.paste("#2044c6", (20, 20, 80, 80))
    art.paste("#fa4527", (10, 10, 18, 18))
    red, green, blue = ImageColor.getrgb(cover_palette(art).hero)
    assert blue > max(red, green)


def test_invalid_missing_and_transparent_art_keep_classic_colors():
    song = SongInfo(1, "Song", "Artist")
    fallback = render_poster(song)
    assert render_poster(song, b"bad") == fallback
    assert render_poster(song, _png(Image.new("RGBA", (50, 50), (255, 0, 0, 0)))) == fallback
    with Image.open(BytesIO(fallback)) as image:
        assert image.getpixel((53, 109)) == (221, 232, 231)
        assert image.getpixel((20, 20)) == (207, 222, 222)
        assert image.getpixel((20, 83)) == (186, 204, 204)
    radio = parse_program_info(5, {"name": "Radio"})
    red = _png(Image.new("RGB", (20, 20), "red"))
    with Image.open(BytesIO(render_poster(radio, red))) as image:
        assert image.getpixel((20, 20)) == (207, 222, 222)
        assert image.getpixel((20, 100)) == (26, 49, 54)


def test_concurrent_posters_keep_the_same_geometry_and_independent_palettes():
    info = SongInfo(1, "Song", "Artist", bpm=100, tags=("放松",), similar=(("A", "B"),))
    covers = [_png(Image.new("RGB", (100, 100), c)) for c in ("#162346", "#ffc779")]
    with ThreadPoolExecutor(max_workers=2) as pool:
        dark, warm, again = pool.map(lambda art: render_poster(info, art), [*covers, covers[0]])
    assert dark == again
    with Image.open(BytesIO(dark)) as a, Image.open(BytesIO(warm)) as b:
        assert a.size == b.size == (1000, 1146)
        assert a.getpixel((390, 276)) == b.getpixel((390, 276))  # Vinyl
        for y in (0, 84, 484, 710, 810):
            assert a.getpixel((0, y)) != b.getpixel((0, y))
            if y:
                assert a.getpixel((0, y-1)) != a.getpixel((0, y))
