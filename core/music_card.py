"""Identify NetEase cards and shared links without performing network I/O."""

import json
import re
from urllib.parse import parse_qs, urlsplit


def music_id(value: object) -> int | None:
    if isinstance(value, (str, int)) and re.fullmatch(r"[1-9][0-9]{0,17}", str(value)):
        return int(value)
    return None


def parse_music_url(url: object) -> dict | None:
    """Parse one complete NetEase URL, including a short link's Location header."""
    if not isinstance(url, str):
        return None
    try:
        link = urlsplit(url)
        if link.scheme not in ("http", "https") or link.netloc.lower() not in (
            "music.163.com", "y.music.163.com", "www.music.163.com",
        ):
            return None
        if link.fragment.startswith("/") and not link.fragment.startswith("//"):
            link = urlsplit(link.fragment)
        match = re.fullmatch(r"/(?:m/)?(song|program)(?:/([0-9]+))?/?", link.path)
        if not match:
            return None
        item_id = music_id(match[2] or parse_qs(link.query).get("id", [None])[0])
        if not item_id:
            return None
        if match[1] == "program":
            return {"program_id": item_id, "source": "link"}
        return {
            "id": item_id, "name": "网易云音乐", "artist": str(item_id), "source": "link",
        }
    except ValueError:
        return None


def parse_music_card(kind: str, payload: object) -> dict | None:
    """Accept native music segments or Ark music metadata, never plain text."""
    if kind == "music" and isinstance(payload, dict):
        song_id = music_id(payload.get("id"))
        if payload.get("type") == "163" and song_id:
            return {"id": song_id, "name": "网易云音乐", "artist": str(song_id)}
    if kind != "json":
        return None
    if isinstance(payload, str):
        try:
            payload = json.loads(payload)
        except (ValueError, RecursionError):
            return None
    meta = payload.get("meta") if isinstance(payload, dict) else None
    music = meta.get("music") if isinstance(meta, dict) else None
    if not isinstance(music, dict):
        return None
    link = parse_music_url(music.get("jumpUrl") or music.get("jump_url"))
    if not link or "id" not in link:
        return None
    song_id = link["id"]
    name, artist = music.get("title"), music.get("desc")
    return {
        "id": song_id,
        "name": name if isinstance(name, str) and name.strip() else "网易云音乐",
        "artist": artist if isinstance(artist, str) and artist.strip() else str(song_id),
    }


def parse_music_link(text: object) -> dict | None:
    """Prefer explicit song/program IDs over short codes requiring a lookup."""
    if not isinstance(text, str):
        return None
    short = None
    for match in re.finditer(
        r"https?://(?:(?:y\.|www\.)?music\.163\.com|163cn\.tv)/[^\s<>\"']+",
        text[:4000].replace(r"\://", "://"), re.IGNORECASE,
    ):
        url = match[0].rstrip(")）]】,，.。!！")
        link = parse_music_url(url)
        if link:
            return link
        code = re.fullmatch(
            r"https?://163cn\.tv/([a-zA-Z0-9_-]{1,64})/?(?:[?#].*)?", url, re.I | re.ASCII
        )
        if code and not short:
            short = {"short_code": code[1], "source": "link"}
    return short
