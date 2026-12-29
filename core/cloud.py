"""Read-only, per-plugin index of the configured NetEase account's cloud tracks."""
import asyncio
import re
import time
from pathlib import PurePosixPath

from astrbot.api import logger

from .music_api import MusicAPI
from .music_card import music_id
from .song_info import _cover as _netease_cover


CLOUD = "ncm_cloud"
PAGE_SIZE = 200
CACHE_SECONDS = 600


def cloud_allowed(config: dict, event) -> bool:
    """Do not infer permission from a previous search or a stored track."""
    if config.get("cloud_enabled") is not True:
        return False
    if getattr(event, "is_admin", lambda: False)() is True:
        return True
    if event.is_private_chat() or not event.get_group_id():
        return False
    groups = re.split(r"[,，;；\s]+", str(config.get("cloud_groups") or ""))
    return str(event.get_group_id()) in groups


TRACK_NUMBER_PREFIX = re.compile(r"^\d{1,3}\s*[.、]\s*")


def _text(value: object) -> str:
    return " ".join(value.split())[:150] if isinstance(value, str) else ""


def _strip_track_number(text: str) -> str:
    cleaned = TRACK_NUMBER_PREFIX.sub("", text, count=1).strip()
    return cleaned or text


def _parse_cloud_title_artist(name: str, artist: str) -> tuple[str, str]:
    """Clean raw uploaded filenames like '周杰伦 - 10.反方向的钟' when artist is missing."""
    if artist and artist != "未知歌手":
        return name, artist
    parts = [part.strip() for part in re.split(r"\s+-\s+", name, maxsplit=1)]
    if len(parts) == 2 and parts[0] and parts[1]:
        left, right = parts
        if TRACK_NUMBER_PREFIX.match(left) and not TRACK_NUMBER_PREFIX.match(right):
            return _strip_track_number(left), right
        return _strip_track_number(right), left
    return _strip_track_number(name), ""


def _track(row: object) -> dict | None:
    if not isinstance(row, dict):
        return None
    simple = row.get("simpleSong")
    simple = simple if isinstance(simple, dict) else {}
    sid = music_id(row.get("songId")) or music_id(simple.get("id"))
    if not sid:
        return None
    filename = PurePosixPath(_text(row.get("fileName")).replace("\\", "/")).stem
    raw_name = _text(row.get("songName")) or _text(simple.get("name")) or filename
    if not raw_name:
        return None
    raw_artist = _text(row.get("artist"))
    artists = simple.get("ar") or simple.get("artists")
    if not raw_artist and isinstance(artists, list):
        raw_artist = " / ".join(filter(None, (
            _text(item.get("name")) for item in artists if isinstance(item, dict)
        )))[:150]
    name, artist = _parse_cloud_title_artist(raw_name, raw_artist)
    album_obj = simple.get("al")
    album = _text(row.get("album")) or (
        _text(album_obj.get("name")) if isinstance(album_obj, dict) else ""
    )
    cover = ""
    if isinstance(album_obj, dict):
        cover = _netease_cover(album_obj.get("picUrl"))
    return {"id": sid, "source": CLOUD, "name": name, "artist": artist or "未知歌手",
            "cover": cover, "album": album}


class CloudCatalog:
    """Publish only complete snapshots. Concurrent searches share a single refresh."""

    def __init__(self, api: MusicAPI):
        self.api = api
        self.tracks: dict[int, dict] = {}
        self.capacity = ""
        self._expires = 0.0
        self._task: asyncio.Task | None = None
        self.error = ""

    async def _load(self) -> None:
        tracks = {}
        offset = 0
        capacity = ""
        for _ in range(500):
            payload = await self.api._get_json(
                self.api._api_url("user/cloud"),
                params={"limit": PAGE_SIZE, "offset": offset, "timestamp": int(time.time() * 1000)},
                use_auth=True,
            )
            if not isinstance(payload, dict) or payload.get("code") != 200:
                raise ValueError("cloud request failed")
            items = payload.get("data")
            if not isinstance(items, list):
                raise ValueError("invalid cloud page")
            if not offset:
                used, total = payload.get("size"), payload.get("maxSize")
                if all(re.fullmatch(r"[0-9]{1,18}", str(value)) for value in (used, total)):
                    capacity = f" · {int(used)/2**30:.2f}/{int(total)/2**30:.2f} GiB"
            previous = len(tracks)
            for item in items:
                song = _track(item)
                if song:
                    tracks.setdefault(song["id"], song)
            offset += len(items)
            count = payload.get("count")
            more = payload.get("hasMore")
            if not isinstance(more, bool):
                more = offset < count if type(count) is int else len(items) >= PAGE_SIZE
            if (items and len(tracks) == previous) or (more and not items):
                raise ValueError("invalid or repeated cloud page")
            if not more:
                self.tracks = tracks
                self.capacity = capacity
                return
        raise ValueError("too many cloud pages")

    async def _refresh(self) -> None:
        try:
            await asyncio.wait_for(self._load(), 60)
        except Exception as error:
            logger.warning(f"云盘索引刷新失败: {type(error).__name__}")
            self.error = "云盘读取失败，请检查登录状态和 /user/cloud 接口。"
            self._expires = time.monotonic() + 30
        else:
            self.error = ""
            self._expires = time.monotonic() + CACHE_SECONDS

    async def ready(self, *, force: bool = False, quick: bool = False) -> bool:
        if not self.api.cookie or self.api.configuration_error:
            self.error = "请先配置网易云 API 和登录 Cookie。"
            return False
        if self._task is None or self._task.done():
            if not force and time.monotonic() < self._expires:
                return not self.error
            self._task = asyncio.create_task(self._refresh())
        try:
            await asyncio.wait_for(asyncio.shield(self._task), 2 if quick else 65)
        except asyncio.TimeoutError:
            return False
        return not self.error

    async def search(self, keyword: str, *, quick: bool = False) -> list[dict]:
        if not await self.ready(quick=quick):
            return []
        folded = keyword.casefold()
        tokens = folded.split()
        matches = []
        for song in self.tracks.values():
            text = f"{song['name']} {song['artist']} {song['album']}".casefold()
            if all(token in text for token in tokens):
                matches.append(song)
        matches.sort(key=lambda s: s["name"].casefold() != folded)
        return [song.copy() for song in matches[:10]]

    async def close(self) -> None:
        if self._task and not self._task.done():
            self._task.cancel()
            await asyncio.gather(self._task, return_exceptions=True)
        self.tracks.clear()
        self._expires = 0.0
