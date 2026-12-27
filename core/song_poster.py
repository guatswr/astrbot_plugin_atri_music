"""Render a compact listening guide locally, without uploading user data."""

import re
from functools import lru_cache
from io import BytesIO
from math import cos, hypot, pi
from pathlib import Path

from PIL import Image, ImageDraw, ImageFilter, ImageFont, ImageOps

from .cover_palette import CLASSIC, Palette, cover_palette
from .id_barcode import barcode_widths
from .song_info import ProgramInfo, SongInfo


ASSETS = Path(__file__).resolve().parents[1] / "assets"
FONT = ASSETS / "fonts/DroidSansFallback.ttf"
MAST_H = 84
RECORD_DY = 10
WIDTH = 1000


def _clock(seconds: int) -> str:
    return f"{seconds // 60:02}:{seconds % 60:02}"


def _likes(count: int) -> str:
    return f"{count} 赞" if count < 10000 else f"{count / 10000:.1f} 万赞"


def _two_lines(text: str, size: int, width: int) -> tuple[str, str]:
    """Wrap into two lines; hide whatever does not fit behind an ellipsis."""
    font = _font(size)
    cut, high = 0, len(text)
    while cut < high:
        mid = (cut + high + 1) // 2
        if font.getlength(text[:mid]) <= width:
            cut = mid
        else:
            high = mid - 1
    return text[:cut], (_fit(text[cut:], size, width) if text[cut:] else "")


def _listening_tip(info: SongInfo) -> tuple[str, str] | None:
    """Keep explanations tied to known attributes, without guessing the song's story."""
    if "歌声合成" in info.genre:
        return (
            "歌声合成",
            "创作者用音符和歌词控制合成歌声。听一听长音的尾部，"
            "你能分辨出音高的滑动和颤动吗？",
        )
    if info.chorus:
        return (
            "听辨副歌",
            f"从 {_clock(max(0, info.chorus[0] - 10))} 开始听，"
            "对比进入副歌前后的旋律和伴奏。哪些声音留了下来，哪些刚刚加入？",
        )
    if "纯音乐" in info.language:
        return (
            "追踪主旋律",
            "试着哼出最容易记住的一小段旋律。它再次出现时，"
            "留意演奏它的乐器和背后的节奏有没有变化。",
        )
    if any("编曲" in role for role, _ in info.credits):
        return (
            "编曲在做什么？",
            "同一段旋律可以配上不同的节奏与乐器。第二遍听时，"
            "暂时放下主旋律，跟着低音走一遍，听听它如何衬托旋律。",
        )
    if "逐字" in info.lyrics:
        return (
            "逐字歌词",
            "普通时间轴标出每句的起点，逐字时间轴还能标出字词的时长。"
            "试试找出一句里唱得最久的字。",
        )
    return None


@lru_cache(maxsize=20)
def _font(size: int) -> ImageFont.FreeTypeFont:
    return ImageFont.truetype(str(FONT), size)


def _fit(text: str, size: int, width: int) -> str:
    font = _font(size)
    if font.getlength(text) <= width:
        return text
    low, high = 0, len(text)
    while low < high:
        mid = (low + high + 1) // 2
        if font.getlength(text[:mid] + "…") <= width:
            low = mid
        else:
            high = mid - 1
    return text[:low] + "…"


@lru_cache(maxsize=1)
def _vinyl() -> Image.Image:
    """Cache the grooves and two opposing reflections separately from album art."""
    disc = Image.new("RGBA", (396, 396))
    ImageDraw.Draw(disc).ellipse((23, 31, 373, 381), fill=(26, 49, 54, 40))
    disc = disc.filter(ImageFilter.GaussianBlur(9))
    pixels = disc.load()
    for y in range(22, 374):
        for x in range(22, 374):
            dx, dy = x - 197.5, y - 197.5
            radius = hypot(dx, dy)
            if radius >= 176 or radius < 115:
                continue
            light = ((dx - dy) / (1.414214 * radius)) ** 6
            groove = cos(2 * pi * radius / 3.4)
            value = int(13 + 47 * light + (4 + 3 * light) * groove)
            if radius >= 172:
                value = int(6 + (35 + 65 * light) * (1 - abs(radius - 174) / 2))
            elif radius < 121:
                value = int(5 + 10 * light)
            alpha = int(min(1, 176 - radius) * 255)
            pixels[x, y] = (value, value, value + 2, alpha)
    return disc


def _sleeve(art: bytes, size: int) -> tuple[Image.Image, bool]:
    """Decode once for both rendering and color extraction; never sample fallback art."""
    if art:
        try:
            with Image.open(BytesIO(art), formats=("JPEG", "PNG", "WEBP")) as cover:
                if cover.width * cover.height <= 4000000:
                    if "A" in cover.getbands() or "transparency" in cover.info:
                        rgba = ImageOps.fit(
                            cover.convert("RGBA"), (size, size), Image.Resampling.LANCZOS
                        )
                        if rgba.getchannel("A").getbbox():
                            rgb = Image.new("RGB", rgba.size, "white")
                            rgb.paste(rgba, mask=rgba)
                            return rgb, True
                    else:
                        return ImageOps.fit(
                            cover.convert("RGB"), (size, size), Image.Resampling.LANCZOS
                        ), True
        except (OSError, ValueError, Image.DecompressionBombError):
            pass
    with Image.open(ASSETS / "fallback_cover.png") as fallback:
        image = ImageOps.fit(fallback.convert("RGB"), (size, size), Image.Resampling.LANCZOS)
        return image, False


def _record(pic: Image.Image, sleeve: Image.Image) -> None:
    disc = _vinyl()
    pic.paste(disc, (33, 78 + RECORD_DY), disc)
    mask = Image.new("L", (944, 944))
    ImageDraw.Draw(mask).ellipse((0, 0, 943, 943), fill=255)
    mask = mask.resize((236, 236), Image.Resampling.LANCZOS)
    pic.paste(sleeve, (113, 158 + RECORD_DY), mask)


def _song_rows(info: SongInfo, audio: str) -> list[tuple[str, str]]:
    facts = [
        *info.aliases, ("专辑", info.album), ("发行日期", info.released),
        ("曲风", info.genre), ("语种", info.language),
    ]
    if info.chorus:
        start, end = info.chorus
        facts.append(("副歌片段", f"{_clock(start)}  –  {_clock(end)}"))
    facts.extend([*info.credits, *info.awards, ("歌词版本", "  /  ".join(info.lyrics)),
                  ("本次下载", audio)])
    stats = []
    if info.popularity is not None:
        stats.append(f"热度 {info.popularity}")
    if info.comments is not None:
        stats.append(f"{info.comments:,} 条评论")
    if info.mv:
        stats.append("有 MV")
    if stats:
        facts.append(("网易云", "   ·   ".join(stats)))
    return [(k, v) for k, v in facts if v]


def _tip(info: SongInfo) -> tuple[str, str, str] | None:
    if info.hot_comment:
        user = _fit(info.hot_comment_user, 33, 430) if info.hot_comment_user else ""
        return (
            "热门评论" + (f"   /   {user}" if user else ""),
            info.hot_comment,
            _likes(info.hot_comment_likes) if info.hot_comment_likes else "",
        )
    guide = _listening_tip(info)
    return ("听听看   /   " + guide[0], guide[1], "") if guide else None


def _style_lines(desc: str) -> list[str]:
    """Prefer complete sentences within three lines of mobile-sized text."""
    sentences = re.split(r"(?<=[。！？])", desc)
    body = ""
    for part in sentences:
        if body and _font(31).getlength(body + part) > 2640:
            break
        body += part
    lines = []
    while body and len(lines) < 3:
        line = _fit(body, 31, 894)
        if line != body and len(lines) < 2:
            line = line[:-1]
            if body[len(line)] in "，、。；：！？）”":
                line = line[:-1]
        lines.append(line)
        body = body[len(line):].lstrip()
    return lines


def _radio_hero(pic: Image.Image, info: ProgramInfo, sleeve: Image.Image) -> None:
    draw = ImageDraw.Draw(pic)
    draw.rectangle((0, 84, WIDTH, 483), CLASSIC.title)
    mask = Image.new("L", (308, 308))
    ImageDraw.Draw(mask).rounded_rectangle((0, 0, 307, 307), 18, fill=255)
    draw.rounded_rectangle((58, 137, 366, 445), 18, fill="#10252A")
    pic.paste(sleeve, (50, 129), mask)
    meta = []
    if info.episode:
        meta.append(f"第 {info.episode:02} 期")
    if info.duration:
        meta.append(_clock(info.duration))
    draw.text((411, 157), "    /    ".join(meta), font=_font(32), fill="#F5A48D", anchor="lm")
    title = info.title or info.station or "网易云电台"
    size = 54 if _font(54).getlength(title) <= 535 else 45
    lines = [s for s in _two_lines(title, size, 535) if s]
    for i, line in enumerate(lines):
        draw.text((410, 252 + 60*i - 30*(len(lines)-1)), line,
                  font=_font(size), fill=CLASSIC.paper, stroke_width=1, anchor="lm")
    if info.artist:
        draw.text((411, 354), _fit("主播   " + info.artist, 32, 536),
                  font=_font(32), fill=CLASSIC.hero, anchor="lm")
    for i in range(55):
        x = 413 + i * 10
        draw.line((x, 439, x, 413 if i % 5 == 0 else 426), "#8BA8A7", 3)
    draw.line((682, 402, 682, 442), CLASSIC.accent, 6)


def _masthead(draw, text, palette: Palette, title: str, number: str) -> None:
    draw.rectangle((0, 0, WIDTH, MAST_H - 1), palette.mast)
    draw.line((0, MAST_H - 1, WIDTH, MAST_H - 1), palette.mast_line, 1)
    draw.rounded_rectangle((50, 21, 148, 63), 7, palette.title)
    text(99, 41, "ATRI", 26, palette.mast, 1, "mm")
    text(168, 41, title, 35, palette.title, 1)

    widths = barcode_widths(number)
    if not widths:
        return
    # Two pixels per module and clear space on both sides, even for 18 digits.
    end = 950 - round(_font(26).getlength(number)) - 44
    x = end - 2 * sum(widths)
    bar_color = palette.title
    if palette.dark:
        # Some barcode readers cannot detect light bars on a dark background.
        draw.rounded_rectangle((x - 20, 21, end + 19, 63), 7, palette.mast_text)
        bar_color = palette.mast
    for index, width in enumerate(widths):
        if index % 2 == 0:
            draw.rectangle((x, 25, x + 2 * width - 1, 58), bar_color)
        x += 2 * width
    text(950, 41, number, 26, palette.title, anchor="rm")


def render_poster(info: SongInfo | ProgramInfo, art: bytes = b"", audio: str = "") -> bytes:
    """Build a song or radio guide, reserving space only for available data."""
    radio = isinstance(info, ProgramInfo)
    sleeve, has_cover = _sleeve(art, 308 if radio else 236)
    palette = cover_palette(sleeve) if has_cover and not radio else CLASSIC
    if isinstance(info, ProgramInfo):
        rows = [(k, v) for k, v in (
            ("所属电台", info.station), ("节目分类", info.category),
            ("发布时间", info.published), ("本次下载", audio),
        ) if v]
        mast, number = "声音档案", str(info.program_id)
        style_lines, chips, similar, tip = [], [], (), None
        stats = info.stats
        bpm = 0
    else:
        rows = _song_rows(info, audio)
        mast, number = "唱片档案", str(info.song_id)
        style_lines = _style_lines(info.style_desc)
        chips = [(tag, True) for tag in info.instruments] + [
            (tag, False) for tag in info.tags if tag not in info.instruments
        ]
        similar, tip, stats, bpm = info.similar, _tip(info), (), info.bpm
    y = 484 + (226 if bpm else 0)
    height = y + len(rows) * 72 + 130 + (195 if tip else 0)
    height += (100 if chips else 0) + (148 if stats else 0)
    height += (94 + 44 * len(style_lines)) if style_lines else 0
    height += 206 if similar else 0
    pic = Image.new("RGB", (WIDTH, height), palette.paper)
    draw = ImageDraw.Draw(pic)

    def text(x, y, value, size, color=palette.ink, stroke=0, anchor="lm"):
        draw.text((x, y), value, font=_font(size), fill=color,
                  stroke_width=stroke, anchor=anchor)

    draw.rectangle((0, 0, WIDTH, 483), palette.hero)
    _masthead(draw, text, palette, mast, number)
    if isinstance(info, ProgramInfo):
        _radio_hero(pic, info, sleeve)
    else:
        _song_hero(pic, draw, text, info, sleeve, palette)
    if bpm:
        _beat_guide(draw, text, bpm, palette)
    if stats:
        draw.rectangle((0, y, WIDTH, y+147), palette.beat)
        for i, (label, count) in enumerate(stats):
            x = 50 + int((i + 0.5) * 900 / len(stats))
            if count >= 100000000:
                value = f"{count / 100000000:.1f} 亿"
            elif count >= 1000000:
                value = f"{count / 10000:.1f} 万"
            else:
                value = f"{count:,}"
            text(x, y+53, value, 38, palette.ink, 1, "mm")
            text(x, y+106, label, 28, palette.secondary, anchor="mm")
        y += 148
    if chips:
        x = 50
        for tag, instrument in chips:
            label = _fit(tag, 29, 200)
            width = round(_font(29).getlength(label)) + 48
            if x + width > 950:
                break
            color = palette.instrument if instrument else palette.tag
            draw.rounded_rectangle((x, y+25, x+width, y+81), 28, color)
            label_color = palette.instrument_text if instrument else palette.secondary
            text(x+24, y+53, label, 29, label_color, 1)
            x += width + 14
        y += 100
    if style_lines and isinstance(info, SongInfo):
        genre = info.genre.split(" / ")[0].split("-", 1)[-1]
        heading = "曲风小百科   /   " + genre
        if info.style_en:
            heading += "   " + info.style_en
        text(51, y+38, _fit(heading, 33, 892), 33, palette.ink, 1)
        for i, line in enumerate(style_lines):
            text(51, y+91 + i*44, line, 31, palette.secondary)
        y += 94 + 44 * len(style_lines)
        draw.line((50, y, 950, y), palette.rule, 2)
    for label, value in rows:
        if len(label) > 5:
            label = label.replace("、", "·")
        label_size = 28 if len(label) > 5 else 31
        label_width = min(415, max(177, int(_font(label_size).getlength(label)) + 30))
        if label in ("副歌片段", "单曲获奖", "单曲提名", "专辑获奖", "专辑提名"):
            draw.rectangle((29, y+20, 36, y+52), palette.accent)
        text(51, y+36, _fit(label, label_size, label_width-20), label_size, palette.muted)
        width = 894 - label_width
        value_size = 34 if _font(34).getlength(value) <= width else 29
        text(51+label_width, y+36, _fit(value, value_size, width), value_size, palette.ink, 1)
        y += 72
        draw.line((50, y, 950, y), palette.rule, 1)
    if similar:
        draw.rectangle((0, y, WIDTH, y+205), palette.related)
        text(51, y+43, "相似推荐", 30, palette.secondary, 1)
        for i, (name, artist) in enumerate(similar):
            x = 51 + i*470
            width = 418 if len(similar) > 1 else 892
            if i:
                draw.line((490, y+83, 490, y+172), palette.mast_line, 2)
            text(x, y+103, _fit(name, 35, width), 35, palette.ink, 1)
            text(x, y+158, _fit(artist, 29, width), 29, palette.secondary)
        y += 206
    if tip:
        heading, body, side = tip
        text(51, y+48, heading, 33, palette.ink, 1)
        if side:
            text(949, y+48, side, 27, palette.muted, anchor="rm")
        first, second = _two_lines(body, 31, 894)
        text(51, y+101, first, 31, palette.muted)
        if second:
            text(51, y+146, second, 31, palette.muted)
        y += 195
        draw.line((50, y, 950, y), palette.rule, 1)
    draw.rectangle((51, y+47, 60, y+81), palette.accent)
    credit = "网易云音乐电台" if radio else "网易云音乐与歌曲百科"
    text(80, y+64, "资料来自" + credit, 27, palette.muted)
    text(949, y+64, "ATRI   /   " + ("RADIO" if radio else "MUSIC"), 27, palette.ink, 1, "rm")
    buf = BytesIO()
    pic.save(buf, "PNG")
    return buf.getvalue()


def _song_hero(
    pic: Image.Image, draw, text, info: SongInfo, sleeve: Image.Image, palette: Palette,
) -> None:
    _record(pic, sleeve)
    if info.duration:
        text(462, 143, _clock(info.duration), 36, palette.subtitle, 1)
        draw.line((595, 144, 950, 144), palette.track, 5)
        if info.chorus:
            a, b = (595 + round(t / info.duration * 355) for t in info.chorus)
            draw.line((a, 144, b, 144), palette.highlight, 12)
    size = 56 if _font(56).getlength(info.title) <= 966 else 44
    rest = info.title
    lines = []
    while rest and len(lines) < 3:
        if _font(size).getlength(rest) <= 482 or len(lines) == 2:
            lines.append(_fit(rest, size, 482))
            break
        n = len(_fit(rest, size, 482)) - 1
        space = rest.rfind(" ", 0, n+1)
        if space >= n // 2:
            n = space
        lines.append(rest[:n])
        rest = rest[n:].lstrip()
    step = size + 12
    top = 266 - (len(lines)-1) * step // 2
    for i, line in enumerate(lines):
        text(461, top + i * step, line, size, palette.title, 1)
    text(462, 400, _fit(info.artist, 35, 485), 35, palette.subtitle, 1)


def _beat_guide(draw, text, bpm: float, palette: Palette) -> None:
    draw.rectangle((0, 484, WIDTH, 709), palette.beat)
    text(50, 550, f"{bpm:g} BPM", 57, palette.ink, 2)
    text(52, 634, "每分钟的拍数", 30, palette.muted)
    interval = 60 / bpm
    seconds = f"{interval:.2f}".rstrip("0").rstrip(".")
    hint = f"跟着节拍，每隔约 {seconds} 秒轻拍一下"
    text(394, 547, hint, 29 if len(seconds) > 4 else 31, palette.ink, 1)
    draw.line((411, 618, 930, 618), palette.beat_line, 3)
    for i in range(5):
        x = 411 + i * 129
        draw.ellipse((x-12, 606, x+12, 630), palette.accent if not i else palette.ink)
        elapsed = f"{interval*i:.2f}".rstrip("0").rstrip(".")
        text(x, 664, elapsed + "s", 24, palette.muted, anchor="mm")
