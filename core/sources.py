"""Source registration and routing. Only trusted plugin code registers providers."""
import asyncio
import re
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from dataclasses import dataclass, field
from itertools import zip_longest
from typing import Protocol
from urllib.parse import urlsplit

from astrbot.api import logger

from .cloud import CLOUD, CloudCatalog
from .local_library import ALLOWED_AUDIO_EXTENSIONS, LocalMusicLibrary
from .music_api import DOWNLOAD_LEVELS, DownloadSource, MusicAPI, prepare_media


@dataclass(frozen=True)
class Track:
    id: str
    name: str
    artist: str


@dataclass(frozen=True)
class Media:
    voice_url: str = field(default="", repr=False)
    file: DownloadSource | None = None


class MusicSource(Protocol):
    """Extension contract. Return stable IDs in search and fresh URLs in resolve."""

    async def search(self, keyword: str, limit: int) -> list[Track]: ...

    async def resolve(self, track_id: str, quality: str | None) -> Media: ...

    async def close(self) -> None: ...


def _valid_url(value: object) -> bool:
    if not isinstance(value, str) or any(char.isspace() for char in value):
        return False
    try:
        parts = urlsplit(value)
        return bool(parts.scheme in ("http", "https") and parts.hostname
                    and not parts.username and not parts.password and parts.port != 0)
    except ValueError:
        return False


def _validated(media: Media, quality: str | None) -> Media:
    if not isinstance(media, Media):
        return Media()
    file = media.file if quality else None
    if not (isinstance(file, DownloadSource) and _valid_url(file.url)
            and isinstance(file.extension, str) and file.extension in ALLOWED_AUDIO_EXTENSIONS
            and file.quality in DOWNLOAD_LEVELS
            and (file.size is None or type(file.size) is int and file.size >= 0)):
        file = None
    audio = media.voice_url if _valid_url(media.voice_url) else ""
    return Media(audio or (file.url if file else ""), file)


class SourceRegistry:
    """Route built-in and extension sources without leaking credentials between them."""

    def __init__(self) -> None:
        self._extra: dict[str, MusicSource] = {}

    def register(self, key: str, source: MusicSource) -> None:
        if (not re.fullmatch(r"[a-z][a-z0-9_]{0,31}", key)
                or key in {"library", "netease", "link", CLOUD} or key in self._extra):
            raise ValueError("音源标识无效或已注册")
        required = ("search", "resolve", "close")
        if not all(callable(getattr(source, name, None)) for name in required):
            raise TypeError("音源需要实现 search、resolve 和 close")
        self._extra[key] = source

    async def _search_extra(self, key: str, keyword: str) -> list[dict]:
        try:
            rows = await asyncio.wait_for(self._extra[key].search(keyword, 10), 8)
            if not isinstance(rows, list):
                return []
            songs = []
            for row in rows[:10]:
                if not isinstance(row, Track) or not isinstance(row.id, str):
                    continue
                if not re.fullmatch(r"[A-Za-z0-9_.:-]{1,64}", row.id):
                    continue
                if not all(isinstance(t, str) and t.strip() for t in (row.name, row.artist)):
                    continue
                songs.append({"source": key, "id": row.id, "cover": "",
                              "name": " ".join(row.name.split())[:150],
                              "artist": " ".join(row.artist.split())[:150]})
            return songs
        except Exception as error:
            logger.warning(f"音源 {key} 搜索失败: {type(error).__name__}")
            return []

    async def _search_netease(self, api: MusicAPI, keyword: str) -> list[dict]:
        try:
            return [dict(song, source="netease") for song in await api.search(keyword)]
        except Exception as error:
            logger.warning(f"网易云搜索失败: {type(error).__name__}")
            return []

    async def search(
        self, library: LocalMusicLibrary, api: MusicAPI, keyword: str, operation: str,
        *, cloud: CloudCatalog | None = None,
    ) -> list[dict]:
        """Local first, then interleave remote results in registration order."""
        local = []
        if operation != "broadcast":
            local = await asyncio.to_thread(library.search, keyword, limit=10)
            if operation == "ai" and local:
                return local[:1]
        lookups = []
        include_cloud = cloud is not None and operation in ("play", "favorite")
        if include_cloud:
            lookups.append(cloud.search(keyword, quick=True))
        if not api.configuration_error:
            lookups.append(self._search_netease(api, keyword))
        if operation != "broadcast":
            lookups.extend(self._search_extra(key, keyword) for key in self._extra)
        groups = await asyncio.gather(*lookups)
        songs = []
        seen = set()
        # A full local results page must not hide all cloud matches.
        if include_cloud and groups[0]:
            groups.insert(0, local)
            local = []
        for batch in (local, *zip_longest(*groups)):
            for song in batch:
                if not song:
                    continue
                # Keep cloud versions selectable alongside their public matches.
                identity = ((CLOUD, song["id"]) if song.get("source") == CLOUD else
                            (song["name"].casefold(), song["artist"].casefold()))
                if identity not in seen:
                    seen.add(identity)
                    songs.append(song)
                    if len(songs) == 10 or operation == "ai":
                        return songs
        return songs

    @asynccontextmanager
    async def media(
        self, api: MusicAPI, song: dict, quality: str | None, *, allow_preview: bool = True,
    ) -> AsyncIterator[tuple[str, asyncio.Future[DownloadSource | None]]]:
        """Preserve the built-in concurrent lookup and never reroute an unknown ID."""
        key = song.get("source", "netease")
        if key == CLOUD:
            async with prepare_media(
                api, int(song["id"]), quality, allow_preview=False, cloud=True
            ) as pair:
                yield pair
            return
        if key in ("netease", "link"):
            async with prepare_media(api, song["id"], quality, allow_preview=allow_preview) as pair:
                yield pair
            return
        provider = self._extra.get(key)
        resolved = Media()
        if provider is not None:
            try:
                result = await asyncio.wait_for(provider.resolve(str(song["id"]), quality), 12)
                resolved = _validated(result, quality)
            except Exception as error:
                logger.warning(f"音源 {key} 解析失败: {type(error).__name__}")
        ready = asyncio.get_running_loop().create_future()
        ready.set_result(resolved.file)
        yield resolved.voice_url, ready

    async def close(self) -> None:
        async def shutdown(source: MusicSource) -> None:
            try:
                await asyncio.wait_for(source.close(), 5)
            except Exception as error:
                logger.warning(f"音源关闭失败: {type(error).__name__}")

        providers = list(self._extra.values())
        self._extra.clear()
        await asyncio.gather(*(shutdown(provider) for provider in providers))
