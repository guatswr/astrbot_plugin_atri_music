"""Normalize NetEase track, encyclopedia and radio metadata for listening guides."""

import re
import unicodedata
from collections.abc import Iterator
from dataclasses import dataclass
from datetime import date, datetime, timedelta, timezone
from urllib.parse import urlsplit

from .music_card import music_id


def _text(value: object) -> str:
    return " ".join(value[:500].split()) if isinstance(value, str) else ""


def _obj(value: object) -> dict:
    return value if isinstance(value, dict) else {}


def _rows(value: object) -> list[dict]:
    return [item for item in value[:100] if isinstance(item, dict)] if isinstance(value, list) else []


def _title(row: dict) -> str:
    return _text(_obj(_obj(row.get("uiElement")).get("mainTitle")).get("title"))


def _summary_labels(summary: dict, label: str) -> tuple[str, ...]:
    for block in _rows(summary.get("blocks")):
        if block.get("code") != "SONG_PLAY_ABOUT_SONG_BASIC":
            continue
        for item in _rows(block.get("creatives")):
            if _title(item) == label:
                return _names([_title(r) for r in _rows(item.get("resources"))])
    return ()


def _wiki_blocks(wiki: dict) -> Iterator[tuple[str, list[dict]]]:
    for outer in _rows(wiki.get("blocks")):
        for block in _rows(_obj(outer.get("rnData")).get("blocks")):
            info = _obj(block.get("blockInfo"))
            label = (_text(info.get("blockName")) or _text(info.get("title"))
                     or _text(block.get("title")))
            yield label, _rows(info.get("wikiSubElementVos"))


def _basic(wiki: dict) -> dict:
    for label, rows in _wiki_blocks(wiki):
        fields = {_text(row.get("title")): row for row in rows}
        if "基本信息" in label or (
            not label and fields.keys() & {"语种", "发行时间", "曲风"}
        ):
            return fields
    return {}


def _awards(wiki: dict) -> tuple[tuple[str, str], ...]:
    """Keep a single result per scope, preferring a win over a nomination."""
    best = {}
    for label, rows in _wiki_blocks(wiki):
        scope = {"获奖记录": "单曲", "专辑荣誉": "专辑"}.get(label)
        if not scope:
            continue
        for row in rows:
            result = _text(row.get("content"))
            event, prize = _text(row.get("title")), _text(row.get("subTitle"))
            if not event or not prize or result not in ("获", "获奖", "提名", "入围"):
                continue
            won = result in ("获", "获奖")
            if scope not in best or (won and best[scope][0].endswith("提名")):
                best[scope] = (scope + ("获奖" if won else "提名"), f"{event} · {prize}")
    return tuple(best[key] for key in ("单曲", "专辑") if key in best)


def _similar(summary: dict, song_id: int, title: str) -> tuple[tuple[str, str], ...]:
    songs = []
    seen = {song_id}
    for block in _rows(summary.get("blocks")):
        if block.get("code") != "SONG_PLAY_ABOUT_SIMILAR_SONG":
            continue
        for item in _rows(block.get("creatives")):
            for resource in _rows(item.get("resources")):
                if resource.get("resourceType") != "SONG":
                    continue
                key = music_id(resource.get("resourceId"))
                name = _title(resource)
                subs = _rows(_obj(resource.get("uiElement")).get("subTitles"))
                artist = _text(subs[0].get("title")) if subs else ""
                if not (key and name and artist) or key in seen or name == title:
                    continue
                seen.add(key)
                if (name, artist) not in songs:
                    songs.append((name, artist))
                if len(songs) == 2:
                    return tuple(songs)
    return tuple(songs)


def _names(value: object, exclude: tuple[str, ...] = ()) -> tuple[str, ...]:
    names = map(_text, value[:12]) if isinstance(value, list) else ()
    return tuple(dict.fromkeys(n for n in names if n and n not in exclude))


def parse_style(tag_id: int, response: object) -> tuple[str, str]:
    """Read only the matching genre, normalizing compatibility radicals in prose."""
    if _obj(response).get("code", 200) != 200:
        return "", ""
    data = _obj(_obj(response).get("data"))
    if music_id(data.get("tagId")) != tag_id:
        return "", ""
    desc = unicodedata.normalize("NFKC", _text(data.get("desc"))).replace(",", "，")
    return _text(data.get("enName")), desc


def _credits(data: dict) -> tuple[tuple[str, str], ...]:
    by_role = {}
    for item in _rows(data.get("songCreatorsRoleVos")):
        role = _text(item.get("roleName"))
        if role:
            names = by_role.setdefault(role, [])
            for creator in _rows(item.get("creatorMetaVOS")):
                name = _text(creator.get("artistName"))
                if name and name not in names:
                    names.append(name)
    grouped = {}
    for role, artists in by_role.items():
        if artists:
            grouped.setdefault(" / ".join(artists), []).append(role)
    return tuple(("、".join(roles), names) for names, roles in grouped.items())[:6]


def lyric_types(data: dict) -> tuple[str, ...]:
    """Check for real lines, ignoring metadata, empty timestamps and placeholders."""
    labels = []
    for key, label in (
        ("lrc", "原文"), ("tlyric", "翻译"), ("romalrc", "转写"),
        ("yrc", "逐字"), ("ytlrc", "逐字翻译"), ("yromalrc", "逐字转写"),
    ):
        value = _obj(data.get(key)).get("lyric")
        if not isinstance(value, str):
            continue
        for line in value[:100000].splitlines():
            line = line.strip()
            if not line or line.startswith(("{", "[ar:", "[ti:", "[by:", "[al:")):
                continue
            if key.startswith("y"):
                if not re.search(r"\[\d+,\d+\]\(\d+,\d+,\d+\)\S", line):
                    continue
            else:
                line = re.sub(r"^(?:\[[^\]]*\]\s*)+", "", line)
                if not line or "纯音乐" in line or "暂无歌词" in line:
                    continue
            labels.append(label)
            break
    return tuple(labels)


def _date(value: object, timestamp: object) -> str:
    try:
        return date.fromisoformat(_text(value)).isoformat()
    except ValueError:
        pass
    if type(timestamp) is int and 0 < timestamp < 4102444800000:
        return datetime.fromtimestamp(
            timestamp / 1000, timezone(timedelta(hours=8))
        ).date().isoformat()
    return ""


def _cover(value: object) -> str:
    url = _text(value)
    try:
        link = urlsplit(url)
        host = link.hostname or ""
        if (link.scheme in ("http", "https") and link.netloc == host
                and re.fullmatch(r"p[0-9]+[a-z]*\.music\.126\.net", host)):
            return url
    except ValueError:
        pass
    return ""


@dataclass(frozen=True)
class ProgramInfo:
    program_id: int
    title: str
    artist: str
    cover: str
    duration: int
    episode: int
    station: str
    category: str
    published: str
    stats: tuple[tuple[str, int], ...]


def parse_program_info(program_id: int, program: dict) -> ProgramInfo:
    """Keep episode facts separate from the backing track's placeholder album."""
    radio = _obj(program.get("radio"))
    categories = _names([radio.get("category"), radio.get("secondCategory")])
    fields = (("收听", "listenerCount"), ("点赞", "likedCount"),
              ("评论", "commentCount"), ("分享", "shareCount"))
    stats = tuple((label, program[key]) for label, key in fields
                  if type(program.get(key)) is int and 0 <= program[key] < 10**12)
    duration, episode = program.get("duration"), program.get("serialNum")
    return ProgramInfo(
        program_id=program_id,
        title=_text(program.get("name")) or _text(_obj(program.get("mainSong")).get("name")),
        artist=_text(_obj(program.get("dj")).get("nickname")),
        cover=_cover(program.get("coverUrl")) or _cover(radio.get("picUrl")),
        duration=duration // 1000 if type(duration) is int and 0 < duration < 86400000 else 0,
        episode=episode if type(episode) is int and 0 < episode < 1000000 else 0,
        station=_text(radio.get("name")), category=" / ".join(categories),
        published=_date(None, program.get("createTime")), stats=stats,
    )


@dataclass(frozen=True)
class SongInfo:
    song_id: int
    title: str
    artist: str
    album: str = ""
    cover: str = ""
    duration: int = 0
    released: str = ""
    language: str = ""
    genre: str = ""
    bpm: float = 0
    credits: tuple[tuple[str, str], ...] = ()
    lyrics: tuple[str, ...] = ()
    popularity: int | None = None
    comments: int | None = None
    mv: bool = False
    chorus: tuple[int, int] | None = None
    hot_comment: str = ""
    hot_comment_user: str = ""
    hot_comment_likes: int = 0
    style_id: int = 0
    style_en: str = ""
    style_desc: str = ""
    instruments: tuple[str, ...] = ()
    tags: tuple[str, ...] = ()
    aliases: tuple[tuple[str, str], ...] = ()
    awards: tuple[tuple[str, str], ...] = ()
    similar: tuple[tuple[str, str], ...] = ()


def _hot_comment(response: object) -> tuple[str, str, int]:
    """Pick the most liked public comment from the first comment page."""
    best = ("", "", -1)
    for item in _rows(_obj(response).get("hotComments")):
        content = _text(item.get("content"))
        likes = item.get("likedCount")
        likes = likes if type(likes) is int and likes >= 0 else 0
        if content and likes > best[2]:
            best = (content, _text(_obj(item.get("user")).get("nickname")), likes)
    return (best[0], best[1], max(best[2], 0)) if best[0] else ("", "", 0)


def parse_song_info(song_id: int, responses: dict) -> SongInfo | None:
    """Require matching detail. Missing optional endpoints simply omit fields."""
    detail = _obj(responses.get("song/detail"))
    track = next((s for s in _rows(detail.get("songs"))
                  if str(s.get("id")) == str(song_id)), {})
    title = _text(track.get("name"))
    if not title:
        return None

    def data(key: str) -> dict:
        return _obj(_obj(responses.get(key)).get("data"))

    album = _obj(track.get("al"))
    cover = _cover(album.get("picUrl"))
    wiki, summary = data("song/wiki/info"), data("song/wiki/summary")
    basic = _basic(wiki)
    fields = {k: v.get("content") for k, v in basic.items()}
    styles = _rows(basic.get("曲风", {}).get("wikiSubMetaVos"))
    genres = _summary_labels(summary, "曲风") or _names([s.get("text") for s in styles])
    style_id = next((music_id(s.get("id")) for s in styles
                     if genres and _text(s.get("text")) == genres[0]), None)
    tags = _rows(basic.get("推荐标签", {}).get("wikiSubMetaVos"))
    labels = _names([row.get("text") for row in tags]) or _summary_labels(summary, "推荐标签")
    instruments = _text(fields.get("乐器")).removeprefix("含")
    translations = _names(track.get("tns"), (title,))
    aliases = [("译名", name) for name in translations[:1]]
    for name in _names(track.get("alia"), (title, *translations)):
        source = re.match(r"^原曲\s*[:：]\s*(.+)", name)
        aliases.append(("原曲", source[1]) if source else ("别名", name))
    try:
        bpm = float(str(fields.get("BPM")))
    except ValueError:
        bpm = 0
    duration, pop, mv = track.get("dt"), track.get("pop"), track.get("mv")
    comments = _obj(responses.get("comment/music")).get("total")
    chorus = None
    if type(duration) is int and 0 < duration < 86400000:
        for section in _rows(_obj(responses.get("song/chorus")).get("data")):
            start, end = section.get("startTime"), section.get("endTime")
            if type(start) is int and type(end) is int and 0 <= start < end <= duration:
                if end - start >= 1000:
                    chorus = start // 1000, end // 1000
                    break
    hot = _hot_comment(responses.get("comment/music"))
    return SongInfo(
        song_id=song_id, title=title,
        artist=" / ".join(filter(None, (_text(a.get("name")) for a in _rows(track.get("ar"))))),
        album=_text(album.get("name")), cover=cover,
        duration=duration // 1000 if type(duration) is int and 0 < duration < 86400000 else 0,
        released=_date(fields.get("发行时间"), track.get("publishTime")),
        language=_text(fields.get("语种")), genre=" / ".join(genres),
        style_id=style_id or 0, tags=labels[:3],
        instruments=_names(re.split(r"[、,，/]", instruments))[:3],
        aliases=tuple(aliases[:3]), awards=_awards(wiki),
        similar=_similar(summary, song_id, title),
        bpm=bpm if 1 <= bpm <= 999 else 0,
        credits=_credits(data("song/creators")),
        lyrics=lyric_types(_obj(responses.get("lyric/new"))),
        popularity=pop if type(pop) is int and 0 <= pop <= 100 else None,
        comments=comments if type(comments) is int and comments >= 0 else None,
        mv=type(mv) is int and mv > 0,
        chorus=chorus,
        hot_comment=hot[0], hot_comment_user=hot[1], hot_comment_likes=hot[2],
    )
