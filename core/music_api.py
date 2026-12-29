import asyncio
import time
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from dataclasses import dataclass, field, replace
from pathlib import Path
from urllib.parse import urljoin, urlsplit

import aiohttp
from astrbot.api import logger

from .lyrics import Lyrics, parse_lyrics
from .music_card import music_id, parse_music_url
from .song_info import SongInfo, lyric_types, parse_program_info, parse_song_info, parse_style

REQUEST_TIMEOUT = aiohttp.ClientTimeout(total=12, connect=4)
DOWNLOAD_TIMEOUT = aiohttp.ClientTimeout(total=300, connect=10, sock_read=60)
LYRICS_CACHE_TTL = 600
LYRICS_MISS_TTL = 30
LYRICS_CACHE_MAX = 128
DEFAULT_AUDIO_QUALITY = "exhigh"
DEFAULT_DOWNLOAD_QUALITY = "lossless"
AUDIO_QUALITY_BITRATES = {
    "standard": 128000,
    "higher": 192000,
    "exhigh": 320000,
    "lossless": 999000,
    "hires": 999000,
}


DOWNLOAD_LEVELS = ("hires", "lossless", "exhigh", "higher", "standard")
MAX_PROBE_REDIRECTS = 3
LOSSLESS_FORMATS = ("flac", "wav", "ape")
LOSSY_FORMATS = ("mp3", "aac", "m4a", "ogg", "wma")
PROBE_SUFFIXES = tuple(f".{fmt}" for fmt in (*LOSSLESS_FORMATS, *LOSSY_FORMATS))
SourceRequests = dict[tuple[str, int, str], asyncio.Task]


@dataclass(frozen=True)
class DownloadSource:
    url: str = field(repr=False)
    extension: str
    quality: str
    size: int | None = None


class DownloadTooLargeError(Exception):
    """Raised when a streamed download exceeds its configured byte limit."""


class MusicAPI:
    """网易云音乐 Nodejs API 封装"""

    def __init__(
        self,
        base_url: str,
        audio_quality: str = DEFAULT_AUDIO_QUALITY,
        download_quality: str = DEFAULT_DOWNLOAD_QUALITY,
        cookie: str = "",
    ):
        self.base_url = (base_url or "").strip().rstrip("/")
        self.cookie = str(cookie or "").strip()
        normalized_quality = str(audio_quality or "").strip().lower()
        if normalized_quality not in AUDIO_QUALITY_BITRATES:
            logger.warning(
                f"不支持的播放音质 {audio_quality!r}，将使用 {DEFAULT_AUDIO_QUALITY}"
            )
            normalized_quality = DEFAULT_AUDIO_QUALITY
        self.audio_quality = normalized_quality
        normalized_download_quality = str(download_quality or "").strip().lower()
        if normalized_download_quality not in AUDIO_QUALITY_BITRATES:
            logger.warning(
                f"不支持的下载音质 {download_quality!r}，"
                f"将使用 {DEFAULT_DOWNLOAD_QUALITY}"
            )
            normalized_download_quality = DEFAULT_DOWNLOAD_QUALITY
        self.download_quality = normalized_download_quality
        self._session = None
        self._info_cache: dict[int, tuple[float, SongInfo, bytes]] = {}
        self._style_cache: dict[int, tuple[float, str, str]] = {}
        self._info_slots = asyncio.Semaphore(2)
        self._lyrics_cache: dict[int, tuple[float, Lyrics | None]] = {}
        self._lyrics_inflight: dict[int, asyncio.Task] = {}

    @property
    def configuration_error(self) -> str:
        if not self.base_url:
            return "未配置 nodejs_base_url"
        try:
            parsed = urlsplit(self.base_url)
        except ValueError:
            return "nodejs_base_url 格式无效"
        if parsed.scheme not in {"http", "https"} or not parsed.netloc:
            return "nodejs_base_url 必须是有效的 HTTP(S) 地址"
        if "\r" in self.cookie or "\n" in self.cookie:
            return "nodejs_cookie 不能包含换行符"
        return ""

    def _api_url(self, path: str) -> str:
        """Return a validated API URL, or an empty string when misconfigured."""
        error = self.configuration_error
        if error:
            logger.error(error)
            return ""
        return f"{self.base_url}/{path.lstrip('/')}"

    @staticmethod
    def _is_http_url(value) -> bool:
        if not isinstance(value, str):
            return False
        try:
            parsed = urlsplit(value)
        except ValueError:
            return False
        return parsed.scheme in {"http", "https"} and bool(parsed.netloc)

    async def _get_json(
        self,
        url: str,
        *,
        params: dict | None = None,
        use_auth: bool = False,
    ):
        """Fetch JSON with bounded latency and basic response validation."""
        if not url:
            return None
        session = await self._get_session()
        headers = {"Cookie": self.cookie} if use_auth and self.cookie else None
        try:
            async with session.get(
                url,
                params=params,
                headers=headers,
                timeout=REQUEST_TIMEOUT,
            ) as resp:
                if resp.status != 200:
                    logger.warning(f"API 请求失败: HTTP {resp.status}")
                    return None
                return await resp.json(content_type=None)
        except (aiohttp.ClientError, TimeoutError, ValueError) as e:
            logger.warning(f"API 请求异常: {type(e).__name__}")
            return None

    async def _get_session(self):
        if not self._session or self._session.closed:
            self._session = aiohttp.ClientSession()
        return self._session

    async def _expand_short_link(self, code: str) -> dict | None:
        """Read only the first redirect, never request its destination."""
        session = await self._get_session()
        try:
            async with session.get(
                f"https://163cn.tv/{code}",
                allow_redirects=False,
                timeout=aiohttp.ClientTimeout(total=5, connect=3),
            ) as response:
                if response.status in (301, 302, 303, 307, 308):
                    return parse_music_url(response.headers.get("Location"))
        except (aiohttp.ClientError, asyncio.TimeoutError, ValueError) as error:
            logger.debug(f"网易云短链解析失败: {type(error).__name__}")
        return None

    async def resolve_music_link(self, link: dict) -> dict | None:
        """Resolve a share to a track, keeping program and song IDs distinct."""
        if "short_code" in link:
            link = await self._expand_short_link(link["short_code"])
            if not link:
                return None
        if "program_id" not in link:
            return link

        program_id = link["program_id"]
        data = await self._get_json(
            self._api_url("dj/program/detail"), params={"id": program_id}
        )
        if not isinstance(data, dict) or data.get("code") != 200:
            return None
        program = data.get("program")
        if not isinstance(program, dict):
            return None
        if "id" in program and music_id(program["id"]) != program_id:
            return None
        track = program.get("mainSong")
        track = track if isinstance(track, dict) else {}
        song_id = music_id(track.get("id")) or music_id(program.get("mainSongId"))
        if not song_id:
            return None
        info = parse_program_info(program_id, program)
        return {
            "id": song_id,
            "name": info.title or "网易云音乐",
            "artist": info.artist or str(song_id),
            "program": info,
            "source": "link",
        }

    async def playlist_ids(self, playlist_id: int) -> list[int]:
        """Use trackIds because tracks may contain only the first page."""
        data = await self._get_json(
            self._api_url("playlist/detail"), params={"id": playlist_id}, use_auth=True
        )
        if not isinstance(data, dict) or data.get("code") != 200:
            return []
        playlist = data.get("playlist")
        if not isinstance(playlist, dict):
            return []
        tracks = playlist.get("trackIds") or playlist.get("tracks")
        if not isinstance(tracks, list):
            return []
        return list(dict.fromkeys(
            item["id"] for item in tracks
            if isinstance(item, dict) and type(item.get("id")) is int
            and item["id"] > 0
        ))

    async def search(self, keyword: str, limit: int = 10) -> list:
        url = self._api_url("search")
        params = {"keywords": keyword, "limit": limit}
        data = await self._get_json(url, params=params, use_auth=True)
        if not isinstance(data, dict) or data.get("code") != 200:
            logger.error("搜索接口返回无效数据")
            return []

        result = data.get("result")
        if not isinstance(result, dict):
            return []
        return self._parse_songs(result.get("songs"), limit)

    async def similar_songs(self, song_id: int) -> list[dict]:
        """Resolve NetEase recommendations without reusing a previous media URL."""
        sid = music_id(song_id)
        if not sid or self.configuration_error:
            return []
        data = await self._get_json(
            self._api_url("simi/song"), params={"id": sid, "limit": 10}, use_auth=True
        )
        if not isinstance(data, dict) or data.get("code") != 200:
            return []
        return self._parse_songs(data.get("songs"), 10, exclude=sid)

    @staticmethod
    def _parse_songs(raw_songs: object, limit: int, exclude: int | None = None) -> list[dict]:
        if not isinstance(raw_songs, list):
            return []

        songs = []
        seen = {exclude}
        for item in raw_songs:
            if not isinstance(item, dict):
                continue
            sid = music_id(item.get("id"))
            title = item.get("name")
            if not sid or sid in seen or not isinstance(title, str) or not title.strip():
                continue
            seen.add(sid)
            artists = item.get("artists") or item.get("ar")
            names = [
                row["name"].strip() for row in (artists if isinstance(artists, list) else [])
                if isinstance(row, dict) and isinstance(row.get("name"), str)
                and row["name"].strip()
            ]
            artist = names[0] if names else "未知歌手"
            songs.append({
                "id": sid,
                "name": title.strip(),
                "artist": artist,
                **({"credits": " / ".join(names)} if len(names) > 1 else {}),
                "cover": "",
            })
            if len(songs) >= limit:
                break
        return songs

    async def get_guide_art(self, url: str) -> bytes:
        """Fetch a small NetEase thumbnail without forwarding login headers."""
        if not url:
            return b""
        session = await self._get_session()
        try:
            async with session.get(
                url, params={"param": "480y480"}, allow_redirects=False,
                timeout=aiohttp.ClientTimeout(total=1.5),
            ) as response:
                if response.status == 200:
                    buf = bytearray()
                    async for chunk in response.content.iter_chunked(32768):
                        if len(buf) + len(chunk) > 512 * 1024:
                            return b""
                        buf.extend(chunk)
                    return bytes(buf)
        except (aiohttp.ClientError, asyncio.TimeoutError, ValueError):
            pass
        return b""

    async def _style_info(self, tag_id: int) -> tuple[str, str]:
        """Share genre descriptions across tracks and briefly cache misses."""
        if not tag_id:
            return "", ""
        cached = self._style_cache.get(tag_id)
        if cached and cached[0] > time.monotonic():
            return cached[1], cached[2]
        try:
            data = await asyncio.wait_for(self._get_json(
                self._api_url("style/detail"), params={"tagId": tag_id}
            ), timeout=1.2)
            name, desc = parse_style(tag_id, data)
        except (asyncio.TimeoutError, aiohttp.ClientError, ValueError):
            name, desc = "", ""
        if tag_id not in self._style_cache and len(self._style_cache) >= 128:
            self._style_cache.pop(next(iter(self._style_cache)))
        ttl = 86400 if desc else 90
        self._style_cache[tag_id] = (time.monotonic() + ttl, name, desc)
        return name, desc

    async def get_song_info(self, song_id: int) -> tuple[SongInfo | None, bytes]:
        """Fetch public metadata concurrently and cache only normalized facts."""
        async with self._info_slots:
            cached = self._info_cache.get(song_id)
            if cached and cached[0] > time.monotonic():
                return cached[1], cached[2]

            async def fetch(path: str) -> dict:
                params = {"ids" if path == "song/detail" else "id": song_id}
                if path == "comment/music":
                    params["limit"] = 1
                try:
                    result = await asyncio.wait_for(
                        self._get_json(self._api_url(path), params=params), 1.8
                    )
                except asyncio.TimeoutError:
                    return {}
                if not isinstance(result, dict) or result.get("code", 200) != 200:
                    return {}
                return result

            async def lyrics() -> dict:
                result = await fetch("lyric/new")
                if result.get("nolyric") or lyric_types(result):
                    return result
                return await fetch("lyric")

            paths = (
                "song/detail", "song/wiki/summary", "song/wiki/info",
                "song/creators", "comment/music", "song/chorus", "lyric/new",
            )
            values = await asyncio.gather(
                *(lyrics() if p == "lyric/new" else fetch(p) for p in paths),
                return_exceptions=True,
            )
            info = parse_song_info(song_id, dict(zip(paths, values)))
            if not info:
                return None, b""
            art, style = await asyncio.gather(
                self.get_guide_art(info.cover), self._style_info(info.style_id)
            )
            if style[1]:
                info = replace(info, style_en=style[0], style_desc=style[1])
            if song_id not in self._info_cache and len(self._info_cache) >= 24:
                self._info_cache.pop(next(iter(self._info_cache)))
            ttl = 1800 if info.genre and info.bpm else 90
            self._info_cache[song_id] = (time.monotonic() + ttl, info, art)
            return info, art

    async def get_song_metadata(self, song_id: int) -> tuple[str, str] | None:
        """Resolve (title, artist) from cache or song/detail without credentials."""
        cached = self._info_cache.get(song_id)
        if cached and cached[0] > time.monotonic():
            return cached[1].title, cached[1].artist
        data = await self._get_json(
            self._api_url("song/detail"),
            params={"ids": song_id},
            use_auth=False,
        )
        info = parse_song_info(song_id, {"song/detail": data})
        if not info:
            return None
        return info.title, info.artist

    async def get_cover(self, song_id: int) -> str:
        """通过 meting API 获取封面真实地址"""
        info_url = f"https://api.qijieya.cn/meting/?type=song&id={song_id}"
        data = await self._get_json(info_url)
        if not isinstance(data, list) or not data or not isinstance(data[0], dict):
            return ""
        pic_url = data[0].get("pic", "")
        if not self._is_http_url(pic_url):
            return ""

        session = await self._get_session()
        try:
            async with session.get(
                pic_url,
                allow_redirects=True,
                timeout=REQUEST_TIMEOUT,
            ) as resp:
                if resp.status == 200 and resp.url.scheme in {"http", "https"}:
                    return str(resp.url)
        except (aiohttp.ClientError, TimeoutError, ValueError) as e:
            logger.warning(f"获取封面失败: {type(e).__name__}: {e}")
        return ""

    async def _song_sources(
        self, song_id: int, quality: str, shared_requests: SourceRequests | None = None,
    ) -> AsyncIterator[dict]:
        """Try both API versions, retaining metadata for quality selection."""
        requests = (
            (
                "song/url/v1",
                {"id": song_id, "level": quality},
            ),
            (
                "song/url",
                {"id": song_id, "br": AUDIO_QUALITY_BITRATES[quality]},
            ),
        )

        for path, params in requests:
            # Only share the API response within one delivery. File validation
            # and quality fallback must never hold up the voice consumer.
            key = (path, song_id, quality)
            if shared_requests is None:
                data = await self._get_json(self._api_url(path), params=params, use_auth=True)
            else:
                if key not in shared_requests:
                    shared_requests[key] = asyncio.create_task(
                        self._get_json(self._api_url(path), params=params, use_auth=True)
                    )
                data = await shared_requests[key]
            if not isinstance(data, dict) or data.get("code") != 200:
                continue
            songs = data.get("data", [])
            if (
                not isinstance(songs, list)
                or not songs
                or not isinstance(songs[0], dict)
            ):
                continue

            song = songs[0]
            if str(song.get("id", song_id)) != str(song_id) or song.get("code", 200) != 200:
                continue
            audio_url = song.get("url", "") or ""
            if not self._is_http_url(audio_url):
                continue
            yield song

    @staticmethod
    def _detect_audio_header(header: bytes) -> str | None:
        if len(header) < 12:
            return None
        if header.startswith(b"fLaC"):
            return "flac"
        if header[:4] == b"RIFF" and header[8:12] == b"WAVE":
            return "wav"
        if header.startswith(b"MAC "):
            return "ape"
        if header.startswith(b"ID3") or header[:2] in (
            b"\xff\xfb", b"\xff\xf3", b"\xff\xe3",
            b"\xff\xfa", b"\xff\xf2", b"\xff\xe2",
        ):
            return "mp3"
        if header.startswith(b"OggS"):
            return "ogg"
        if header[4:8] == b"ftyp":
            return "m4a"
        if header[:2] in (b"\xff\xf1", b"\xff\xf9"):
            return "aac"
        if header[:12] == b"\x30\x26\xb2\x75\x8e\x66\xcf\x11\xa6\xd9\x00\xaa":
            return "wma"
        return None

    async def _probe_format(self, url: str) -> str | None:
        """Read only the file signature, without API credentials."""
        session = await self._get_session()
        current_url = url
        header = b""
        for _ in range(MAX_PROBE_REDIRECTS + 1):
            try:
                async with session.get(
                    current_url,
                    headers={"Range": "bytes=0-11", "Accept-Encoding": "identity"},
                    allow_redirects=False,
                    timeout=aiohttp.ClientTimeout(total=5),
                ) as response:
                    status = response.status
                    if status in (301, 302, 303, 307, 308):
                        headers = getattr(response, "headers", None) or {}
                        location = headers.get("Location") or headers.get("location")
                        if not isinstance(location, str) or not location.strip():
                            logger.info(f"格式探测未确认: HTTP {status} 缺少跳转地址")
                            return None
                        next_url = urljoin(current_url, location.strip())
                        if not self._is_http_url(next_url):
                            logger.info(f"格式探测未确认: HTTP {status} 跳转协议无效")
                            return None
                        current_url = next_url
                        continue
                    if status not in (200, 206):
                        logger.info(f"格式探测未确认: HTTP {status}")
                        return None
                    header = await response.content.readexactly(12)
                    break
            except (
                aiohttp.ClientError, asyncio.TimeoutError,
                asyncio.IncompleteReadError, ValueError,
            ) as error:
                logger.info(f"格式探测未确认: {type(error).__name__}")
                return None
        else:
            logger.info("格式探测未确认: 重定向次数过多")
            return None

        detected = self._detect_audio_header(header)
        if detected:
            return detected
        if header.startswith(b"CTENFDAM"):
            logger.info("格式探测未确认: 检测到加密音频容器(ncm)")
        else:
            logger.info(f"格式探测未确认: 未知文件头({header[:8].hex()})")
        return None

    async def get_download_source(
        self, song_id: int, quality: str = DEFAULT_DOWNLOAD_QUALITY,
        *, lossless_only: bool = False, shared_requests: SourceRequests | None = None,
        cloud: bool = False,
    ) -> DownloadSource | None:
        """Compare complete sources, including silent downgrades from either API."""
        best = None
        best_rate = -1
        probes: dict[str, str | None] = {}
        for level_request in DOWNLOAD_LEVELS[DOWNLOAD_LEVELS.index(quality):]:
            async for song in self._song_sources(song_id, level_request, shared_requests):
                if song.get("id") is None or song.get("freeTrialInfo") is not None:
                    continue
                url = song["url"]
                level = song.get("level")
                suffix = Path(urlsplit(url).path).suffix.lower()
                formats = {
                    str(song[key]).lower()
                    for key in ("type", "encodeType")
                    if song.get(key)
                }
                if suffix in PROBE_SUFFIXES:
                    formats.add(suffix[1:])
                # Real FLAC responses sometimes carry encodeType=mp3.
                if len(formats) != 1 or (
                    level in ("lossless", "hires")
                    and not formats.intersection(LOSSLESS_FORMATS)
                ):
                    if url not in probes:
                        probes[url] = await self._probe_format(url)
                        logger.info(
                            f"歌曲 {song_id} 格式核验结果: {probes[url] or '无法确认'}"
                        )
                    fmt = probes[url]
                else:
                    fmt = formats.pop()
                size = song.get("size")
                if type(size) is not int or size <= 0:
                    size = None
                if fmt in LOSSLESS_FORMATS and (
                    level in (None, "lossless", "hires") or cloud
                ):
                    resolved_level = (
                        level if level in DOWNLOAD_LEVELS else "lossless"
                    )
                    return DownloadSource(url, "." + fmt, resolved_level, size)
                if lossless_only or fmt not in LOSSY_FORMATS:
                    continue
                rate = song.get("br")
                if type(rate) is not int or not 0 < rate <= 320000:
                    rate = AUDIO_QUALITY_BITRATES.get(str(level), 0)
                    if rate > 320000:
                        rate = 0
                if rate > best_rate:
                    quality_key = next(
                        (key for key in ("exhigh", "higher", "standard")
                         if rate == AUDIO_QUALITY_BITRATES[key]),
                        f"{rate / 1000:g} kbps" if rate else fmt.upper(),
                    )
                    best = DownloadSource(url, "." + fmt, quality_key, size)
                    best_rate = rate
                    if rate >= AUDIO_QUALITY_BITRATES[level_request]:
                        return best
            if lossless_only or best_rate >= min(AUDIO_QUALITY_BITRATES[level_request], 320000):
                break
        return best

    async def get_song_url(
        self,
        song_id: int,
        quality: str | None = None,
        allow_preview: bool = True,
        *,
        shared_requests: SourceRequests | None = None,
    ) -> str:
        """优先获取非试听的高音质播放地址，并兼容旧版接口。"""
        selected_quality = str(quality or self.audio_quality).strip().lower()
        if selected_quality not in AUDIO_QUALITY_BITRATES:
            logger.warning(
                f"不支持的临时音质 {quality!r}，将使用 {self.audio_quality}"
            )
            selected_quality = self.audio_quality
        preview_url = ""
        async for song in self._song_sources(song_id, selected_quality, shared_requests):
            audio_url = song["url"]
            if song.get("freeTrialInfo") is None:
                return audio_url
            if not preview_url:
                preview_url = audio_url

        if preview_url:
            if self.cookie:
                logger.warning(
                    "音乐服务仅返回试听音源，请检查登录 Cookie 是否过期及账号权限"
                )
            else:
                logger.warning(
                    "音乐服务仅返回试听音源；会员歌曲需配置 nodejs_cookie"
                )
            if not allow_preview:
                logger.error("下载歌曲不使用试听音源")
                return ""
            return preview_url

        logger.error("音源接口未返回可用地址")
        return ""

    async def download_audio(
        self,
        audio_url: str,
        target_path: str | Path,
        max_bytes: int | None = None,
    ) -> bool:
        """Stream an audio URL to disk without buffering the whole song."""
        if not self._is_http_url(audio_url):
            logger.error("拒绝下载无效的音频地址")
            return False

        target = Path(target_path)
        session = await self._get_session()
        try:
            target.parent.mkdir(parents=True, exist_ok=True)
            async with session.get(audio_url, timeout=DOWNLOAD_TIMEOUT) as resp:
                if resp.status not in {200, 206}:
                    logger.warning(f"音频下载失败: HTTP {resp.status}")
                    return False
                content_length = getattr(resp, "headers", {}).get("Content-Length")
                if (
                    max_bytes is not None
                    and content_length
                    and int(content_length) > max_bytes
                ):
                    raise DownloadTooLargeError
                written = 0
                with target.open("wb") as file_obj:
                    async for chunk in resp.content.iter_chunked(256 * 1024):
                        if not chunk:
                            continue
                        if max_bytes is not None and written + len(chunk) > max_bytes:
                            raise DownloadTooLargeError
                        file_obj.write(chunk)
                        written += len(chunk)
                if written == 0:
                    logger.warning("音频下载失败: 响应内容为空")
                    target.unlink(missing_ok=True)
                    return False
                return True
        except DownloadTooLargeError:
            target.unlink(missing_ok=True)
            raise
        except (aiohttp.ClientError, TimeoutError, OSError, ValueError) as e:
            logger.warning(f"音频下载异常: {type(e).__name__}: {e}")
            target.unlink(missing_ok=True)
            return False

    async def get_lyrics(self, song_id) -> Lyrics | None:
        """Fetch lyrics without credentials; concurrent calls share one request."""
        try:
            sid = int(song_id)
        except (TypeError, ValueError):
            return None
        if sid <= 0:
            return None
        hit = self._lyrics_cache.get(sid)
        if hit and hit[0] > time.monotonic():
            return hit[1]
        task = self._lyrics_inflight.get(sid)
        if task is None:
            task = asyncio.create_task(self._load_lyrics(sid))
            self._lyrics_inflight[sid] = task

            def forget(done: asyncio.Task, key: int = sid) -> None:
                if self._lyrics_inflight.get(key) is done:
                    del self._lyrics_inflight[key]

            task.add_done_callback(forget)
        return await asyncio.shield(task)

    async def _load_lyrics(self, sid: int) -> Lyrics | None:
        lyrics = None
        # The new endpoint first; the legacy one only when it failed or had no original.
        for path in ("lyric/new", "lyric"):
            data = await self._get_json(
                self._api_url(path), params={"id": sid}, use_auth=False
            )
            lyrics = parse_lyrics(data)
            if lyrics is not None:
                break
        if lyrics is not None and lyrics.instrumental:
            lyrics = None
        if len(self._lyrics_cache) >= LYRICS_CACHE_MAX:
            self._lyrics_cache.pop(next(iter(self._lyrics_cache)))
        ttl = LYRICS_CACHE_TTL if lyrics else LYRICS_MISS_TTL
        self._lyrics_cache[sid] = (time.monotonic() + ttl, lyrics)
        return lyrics

    @staticmethod
    def format_search_result(songs: list, operation: str = "play") -> str:
        action = {"broadcast": "准备群发", "favorite": "收藏"}.get(operation, "播放")
        lines = ["高性能的亚托莉为你找到了这些歌曲！"]
        for i, s in enumerate(songs, 1):
            key = s.get("source", "netease")
            source = {"library": "[曲库] ", "netease": "", "ncm_cloud": "[云盘] "}.get(key, f"[{key}] ")
            lines.append(f"{i}. {source}{s['name']} - {s['artist']}")
        lines.append("──────────────")
        lines.append(f"回复数字序号，亚托莉马上为你{action}♪")
        return "\n".join(lines)

    async def close(self):
        self._info_cache.clear()
        self._style_cache.clear()
        self._lyrics_cache.clear()
        for task in list(self._lyrics_inflight.values()):
            task.cancel()
        self._lyrics_inflight.clear()
        if self._session and not self._session.closed:
            await self._session.close()


@asynccontextmanager
async def prepare_media(
    api: MusicAPI, song_id: int, file_quality: str | None, *,
    allow_preview: bool = True, cloud: bool = False,
) -> AsyncIterator[tuple[str, asyncio.Task[DownloadSource | None]]]:
    """Yield a playable URL and a pending file lookup owned by this delivery."""
    shared = {"shared_requests": {}} if file_quality and file_quality == api.audio_quality else {}

    async def lookup_file() -> DownloadSource | None:
        if not file_quality:
            return None
        try:
            kwargs = {**shared, **({"cloud": True} if cloud else {})}
            return await api.get_download_source(song_id, file_quality, **kwargs)
        except Exception as error:
            logger.warning(f"获取文件音源失败: {type(error).__name__}")
            return None

    async def lookup_voice() -> str:
        try:
            if not allow_preview:
                return await api.get_song_url(song_id, allow_preview=False, **shared)
            return await api.get_song_url(song_id, **shared)
        except Exception as error:
            logger.warning(f"获取语音音源失败: {type(error).__name__}")
            return ""

    file_task = asyncio.create_task(lookup_file())
    try:
        audio = await asyncio.create_task(lookup_voice())
        if not audio:
            fallback = await file_task
            audio = fallback.url if fallback else ""
        yield audio, file_task
    finally:
        if not file_task.done():
            file_task.cancel()
            await asyncio.gather(file_task, return_exceptions=True)
