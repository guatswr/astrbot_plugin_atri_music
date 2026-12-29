import asyncio
import base64
from pathlib import Path
from typing import Any

from astrbot.api.event import AstrMessageEvent
from astrbot.api import logger

from .cloud import CLOUD
from .delivery import PlaybackResult, send_channels
from astrbot.api.message_components import Plain
from .music_api import DownloadSource
from .lyrics import format_lyrics_message, format_lyrics_nodes
from .music_card import music_id, parse_music_card, parse_music_link
from .song_info import SongInfo
from .daily import GroupTarget
from .state import (
    LIBRARY_SEND_CONCURRENCY,
    LYRICS_MAX_PENDING,
    LYRICS_TIMEOUT,
    QUALITY_DISPLAY_NAMES,
)


class Playback:
    async def _resolve_cloud_song_info(
        self, song: dict
    ) -> tuple[SongInfo | None, bytes]:
        """Load public encyclopedia info for cloud tracks, falling back to search or cloud metadata."""
        song_id = int(song["id"])
        info, art = await self.music.get_song_info(song_id)
        if info:
            return info, art

        name = str(song.get("name") or "").strip()
        artist = str(song.get("artist") or "").strip()
        if artist == "未知歌手":
            artist = ""
        if name:
            keyword = f"{name} {artist}".strip() if artist else name
            candidates = await self.music.search(keyword, limit=5)
            matched_id = self._match_public_song_id(candidates, name, artist)
            if matched_id:
                info, art = await self.music.get_song_info(matched_id)
                if info:
                    if not art and song.get("cover"):
                        art = await self.music.get_guide_art(str(song["cover"]))
                    return info, art

        if not name:
            return None, b""
        cover = str(song.get("cover") or "").strip()
        art = await self.music.get_guide_art(cover) if cover else b""
        return (
            SongInfo(
                song_id=song_id,
                title=name,
                artist=artist,
                album=str(song.get("album") or "").strip(),
                cover=cover,
            ),
            art,
        )

    @staticmethod
    def _match_public_song_id(
        candidates: list[dict], name: str, artist: str
    ) -> int | None:
        target_name = name.casefold()
        target_artist = artist.casefold()
        fallback_id = None
        for item in candidates:
            if not isinstance(item, dict):
                continue
            sid = music_id(item.get("id"))
            title = str(item.get("name") or "").strip().casefold()
            if not sid or title != target_name:
                continue
            if not target_artist:
                return sid
            cand_artists = {
                part.strip().casefold()
                for raw in (item.get("artist"), item.get("credits"))
                if isinstance(raw, str)
                for part in raw.split("/")
                if part.strip()
            }
            if target_artist in cand_artists or any(
                target_artist in cand or cand in target_artist for cand in cand_artists
            ):
                return sid
            if fallback_id is None:
                fallback_id = sid
        return fallback_id

    async def _send_song_info(
        self, event: AstrMessageEvent | GroupTarget, song: dict,
        source: DownloadSource | asyncio.Task[DownloadSource | None] | None = None,
    ) -> str:
        """Send the guide before media. Never make media depend on the guide."""
        if not isinstance(event, GroupTarget) and not self.cfg.get("song_info_poster", True):
            return ""
        info = None

        async def send() -> None:
            nonlocal info
            from .song_poster import render_poster

            if song.get("program"):
                info = song["program"]
                art = await self.music.get_guide_art(info.cover)
            elif song.get("source") == CLOUD:
                info, art = await self._resolve_cloud_song_info(song)
            else:
                info, art = await self.music.get_song_info(int(song["id"]))
            if not info:
                return
            self._apply_song_metadata(song, info.title, info.artist)
            # Show the actual file quality only if it is known at render time.
            ready = source
            if isinstance(source, asyncio.Task):
                ready = source.result() if source.done() else None
            audio = ""
            if ready:
                quality = QUALITY_DISPLAY_NAMES.get(ready.quality, ready.quality)
                fmt = ready.extension.lstrip(".").upper()
                audio = quality if quality == fmt else f"{quality}   ·   {fmt}"
                if ready.size:
                    audio += f"   ·   {ready.size / 1048576:.1f} MiB"
            png = await asyncio.to_thread(render_poster, info, art, audio)
            if self._is_aiocqhttp_event(event):
                encoded = base64.b64encode(png).decode("ascii")
                await self._send_aiocqhttp_message(
                    event, [{"type": "image", "data": {"file": "base64://" + encoded}}]
                )
            else:
                from astrbot.api.message_components import Image

                await event.send(event.chain_result([Image.fromBytes(png)]))

        try:
            await asyncio.wait_for(send(), timeout=5)
        except Exception as error:
            logger.warning(f"跳过档案图片，继续发送歌曲: {type(error).__name__}")
        return info.cover if info else ""

    def _lyrics_allowed(self, event: AstrMessageEvent, song: dict) -> bool:
        """Only send lyrics for online songs delivered in groups."""
        if song.get("source", "netease") not in ("netease", "link") or event.is_private_chat():
            return False
        return bool(event.get_group_id())

    def _schedule_lyrics(self, event: AstrMessageEvent, song: dict) -> None:
        """Queue one lyric message for a delivered song; never raises."""
        try:
            if not self._lyrics_allowed(event, song):
                return
            song_id = int(song["id"])
            message_id = self._event_message_id(event)
            if message_id is not None:
                key = (str(event.get_group_id()), str(message_id), str(song_id))
                if key in self._recent_lyrics:
                    return
                self._recent_lyrics.append(key)
            if self._lyrics_pending >= LYRICS_MAX_PENDING:
                return
            self._lyrics_pending += 1
            task = self._start_background_task(
                self._deliver_lyrics(event, song_id, str(song.get("name", ""))),
                "歌词消息",
            )
            task.add_done_callback(self._lyrics_done)
        except Exception as error:
            logger.warning(f"跳过歌词消息: {type(error).__name__}")

    def _lyrics_done(self, _task: asyncio.Task) -> None:
        self._lyrics_pending = max(0, self._lyrics_pending - 1)

    async def _send_lyrics_forward(
        self, event: AstrMessageEvent | GroupTarget, texts: list[str]
    ) -> None:
        """Send lyric chunks as one merged-forward message in the same group."""
        self_id = str(event.get_self_id() or "").strip()
        uin = self_id if self_id.isdigit() else "10000"
        raw_group_id = event.get_group_id()
        group_id = (
            int(str(raw_group_id))
            if str(raw_group_id).isdigit()
            else raw_group_id
        )
        nodes = [
            {
                "type": "node",
                "data": {
                    "uin": uin,
                    "name": "亚托莉",
                    "user_id": uin,
                    "nickname": "亚托莉",
                    "content": [{"type": "text", "data": {"text": text}}],
                },
            }
            for text in texts
        ]
        try:
            response = await event.bot.api.call_action(
                "send_group_forward_msg",
                group_id=group_id,
                messages=nodes,
            )
            self._ensure_onebot_success(response, "send_group_forward_msg")
            return
        except Exception as direct_error:
            if isinstance(event, GroupTarget):
                raise direct_error
            logger.warning(
                f"send_group_forward_msg 失败，尝试 AstrBot Nodes 合并转发: {direct_error}"
            )
            try:
                from astrbot.api.message_components import Node, Nodes

                forward_nodes = Nodes(
                    [
                        Node(uin=uin, name="亚托莉", content=[Plain(text)])
                        for text in texts
                    ]
                )
                await event.send(event.chain_result([forward_nodes]))
                return
            except Exception as nodes_error:
                logger.warning(f"AstrBot Nodes 合并转发失败: {nodes_error}")
                raise direct_error from nodes_error

    async def _deliver_lyrics(
        self, event: AstrMessageEvent, song_id: int, title: str
    ) -> None:
        """Silently skip when lyrics are missing or any step fails."""
        try:
            lyrics = await asyncio.wait_for(
                self.music.get_lyrics(song_id), timeout=LYRICS_TIMEOUT
            )
            if not lyrics:
                return
            try:
                max_lines = int(self.cfg.get("lyrics_max_lines", 4))
            except (TypeError, ValueError):
                max_lines = 4
            options = dict(
                max_lines=max_lines,
                full=bool(self.cfg.get("lyrics_full_text", False)),
                romaji=bool(self.cfg.get("lyrics_romaji", False)),
            )
            if self._is_aiocqhttp_event(event):
                nodes = format_lyrics_nodes(title, song_id, lyrics, **options)
                if not nodes:
                    return
                try:
                    await self._send_lyrics_forward(event, nodes)
                    return
                except Exception as error:
                    logger.warning(f"歌词合并转发失败，改发单条消息: {type(error).__name__}: {error}")
            text = format_lyrics_message(title, song_id, lyrics, **options)
            if text:
                await self._send_trackable_text(event, text)
        except Exception as error:
            logger.debug(f"跳过歌词消息: {type(error).__name__}")

    async def _send_library_song(
        self,
        event: AstrMessageEvent,
        song: dict,
        cleanup_message_ids: tuple[Any, ...] = (),
        *,
        send_file: bool = False,
        kind: str = "点歌",
    ) -> bool:
        stored_song = await asyncio.to_thread(self.library.get_song, song["id"])
        if not stored_song or not stored_song.get("path"):
            await self._record_delivery(event, kind, song, reason="曲库文件缺失")
            await self._recall_messages(event, *cleanup_message_ids)
            await event.send(event.plain_result("这首曲库歌曲已下架或原文件缺失。"))
            event.stop_event()
            return False

        await self._recall_messages(event, *cleanup_message_ids)
        loading_message_id = await self._send_library_loading_notice(
            event,
            stored_song,
        )
        semaphore = getattr(self, "_library_send_semaphore", None)
        if semaphore is None:
            semaphore = asyncio.Semaphore(LIBRARY_SEND_CONCURRENCY)
            self._library_send_semaphore = semaphore

        async def voice() -> bool:
            try:
                async with semaphore:
                    return await self._send_voice(event, stored_song, stored_song["path"])
            finally:
                if loading_message_id is not None:
                    await self._recall_messages(event, loading_message_id)

        upload = None
        if send_file:
            path = Path(stored_song["path"])
            file_song = (
                {**stored_song, "query": song["query"]}
                if song.get("query")
                else stored_song
            )
            filename = self._download_filename(file_song, "", extension=path.suffix.lower())
            upload = self._send_download_file(event, path, filename)
        result = await send_channels(voice(), upload)
        await self._record_delivery(event, kind, stored_song, *result)
        if send_file and result.voice and not result.file:
            await event.send(event.plain_result("曲库文件上传失败，请检查群文件权限和容量。"))
        if not result.delivered:
            await event.send(event.plain_result("曲库音频发送失败了，请联系管理员检查文件格式"))
        event.stop_event()
        return result.delivered

    async def _send_song(
        self,
        event: AstrMessageEvent,
        song: dict,
        cleanup_message_ids: tuple[Any, ...] = (),
    ) -> bool:
        """群聊点歌并发发送语音和完整文件，任一送达后只发送一次歌词。"""
        return (await self._play_request(event, song, cleanup_message_ids)).delivered

    async def _play_request(
        self, event: AstrMessageEvent, song: dict,
        cleanup_message_ids: tuple[Any, ...] = (), *, ai: bool = False,
    ) -> PlaybackResult:
        """Route all user requests through the same media and accounting policy."""
        group = not ai and bool(event.get_group_id()) and not event.is_private_chat()
        kind = "AI" if ai else "点歌"
        source_key = song.get("source", "netease")
        query = str(song.get("query") or "").strip()
        if source_key == CLOUD:
            current = None
            if self._can_cloud(event) and await self.cloud.ready():
                current = self.cloud.tracks.get(music_id(song.get("id")))
            if not current:
                message = "云盘歌曲已不可用或当前会话没有访问权限。"
                if not ai:
                    await self._recall_messages(event, *cleanup_message_ids)
                    await event.send(event.plain_result(message))
                    event.stop_event()
                return PlaybackResult(False, message)
            song = current.copy()
            if query:
                song["query"] = query
        title = f"《{song['name']}》- {song['artist']}"
        if source_key == "library":
            ok = await self._send_library_song(
                event, song, cleanup_message_ids, send_file=group, kind=kind
            )
            reply = f"亚托莉已经从曲库为你播放{title}啦！" if ok else f"曲库中的{title}暂时无法播放"
            return PlaybackResult(ok, reply)

        quality = self.music.download_quality if group else None
        async with self.sources.media(self.music, song, quality) as (audio, file_task):
            if not audio:
                await self._record_delivery(event, kind, song, reason="无音源")
                message = f"呜……亚托莉暂时找不到《{song['name']}》的音源"
                if not ai:
                    await self._recall_messages(event, *cleanup_message_ids)
                    await event.send(event.plain_result(message))
                    event.stop_event()
                return PlaybackResult(False, message)

            card_sent = False
            if source_key == "netease":
                cover = await self._send_song_info(event, song, file_task)
                cover = cover or await self.music.get_cover(song["id"])
                card_sent = await self._send_card(event, song, audio, cover)
            elif source_key == CLOUD:
                await self._send_song_info(event, song, file_task)
            if not ai:
                await self._recall_messages(event, *cleanup_message_ids)

            async def voice() -> bool:
                notice = await self._send_voice_loading_notice(event) if card_sent else None
                try:
                    return await self._send_voice(event, song, audio)
                finally:
                    if notice is not None:
                        await self._recall_messages(event, notice)

            result = await send_channels(
                voice(), self._send_song_file(event, song, file_task, quality) if group else None
            )
            source = await file_task if group else None

        reason = ""
        if group and not source:
            reason = "云盘格式核验未通过" if source_key == CLOUD else "无完整音源"
        await self._record_delivery(
            event, kind, song, *result, quality=source.quality if source else "",
            reason=reason,
        )
        link = f"{song['name']} - {song['artist']}\n{audio}"
        if source_key == CLOUD:
            link = "云盘语音发送失败，请检查云盘原文件格式或稍后重试。"
        if ai:
            reply = f"亚托莉已经为你播放{title}啦！" if result.voice else link
            return PlaybackResult(result.delivered, reply)
        try:
            if source_key == CLOUD and source and not result.file:
                await event.send(event.plain_result("云盘文件发送失败，请检查群文件权限和容量。"))
            elif source and not result.file:
                await event.send(event.plain_result(
                    f"文件上传失败了……可以先从这里下载：\n{source.url}"
                ))
            elif not result.voice:
                await event.send(event.plain_result(link))
            elif group and not source:
                notice = (
                    "云盘原文件格式未通过核验，已跳过群文件发送。"
                    if source_key == CLOUD
                    else "未获取到完整音源，已跳过文件发送。"
                )
                await event.send(event.plain_result(notice))
        except Exception as error:
            logger.warning(f"发送点歌回退消息失败: {type(error).__name__}")
        if group and result.delivered and source_key == "netease":
            self._schedule_lyrics(event, song)
        event.stop_event()
        return PlaybackResult(result.delivered)

    @staticmethod
    def _apply_song_metadata(song: dict, title: str, artist: str) -> None:
        if title and (not song.get("name") or song.get("name") == "网易云音乐"):
            song["name"] = title
        if artist and (
            not song.get("artist")
            or song.get("artist") == "未知歌手"
            or str(song.get("artist")) == str(song.get("id"))
        ):
            song["artist"] = artist

    @staticmethod
    def _shared_song(event: AstrMessageEvent) -> dict | None:
        raw = getattr(event.message_obj, "raw_message", None)
        segments = (
            raw.get("message") if hasattr(raw, "get") else getattr(raw, "message", None)
        )
        if isinstance(segments, list):
            for segment in segments:
                if not isinstance(segment, dict):
                    continue
                kind, data = segment.get("type"), segment.get("data")
                if kind == "json" and isinstance(data, dict):
                    data = data.get("data")
                song = parse_music_card(kind, data)
                if song:
                    return song
        for component in event.get_messages() or []:
            kind = getattr(component, "type", None)
            if getattr(kind, "value", kind) == "json":
                song = parse_music_card("json", getattr(component, "data", None))
                if song:
                    return song
        return None

    async def _handle_music_card(self, event: AstrMessageEvent) -> None:
        if (
            not self._is_aiocqhttp_event(event)
            or not event.get_group_id()
            or str(event.get_sender_id()) == str(event.get_self_id())
        ):
            return
        song = None
        if self.cfg.get("auto_download_music_card", True):
            song = self._shared_song(event)
        if not song and self.cfg.get("auto_download_music_link", True):
            song = parse_music_link(getattr(event, "message_str", None))
        if not song:
            return
        message_id = self._event_message_id(event)
        if message_id:
            key = (event.get_platform_id(), event.get_group_id(), str(message_id))
            if key in self._recent_cards:
                return
            self._recent_cards.append(key)
        self._start_background_task(self._upload_card_song(event, song), "卡片歌曲下载")

    async def _upload_card_song(self, event: AstrMessageEvent, song: dict) -> None:
        async with self._card_slots:
            if song.get("source") == "link":
                song = await self.music.resolve_music_link(song)
                if not song:
                    await self._record_delivery(event, "分享", {}, reason="链接解析失败")
                    return
            async with self.sources.media(
                self.music, song, "lossless", allow_preview=False
            ) as (voice_url, file_task):
                if not voice_url:
                    await self._record_delivery(event, "分享", song, reason="无完整音源")
                    await event.send(event.plain_result("未获取到完整音源，已跳过下载。"))
                    return
                await self._send_song_info(event, song, file_task)
                if song.get("name") == "网易云音乐":
                    try:
                        metadata = await asyncio.wait_for(
                            self.music.get_song_metadata(int(song["id"])), timeout=3
                        )
                        if metadata:
                            self._apply_song_metadata(song, *metadata)
                    except Exception as error:
                        logger.debug(f"跳过补全歌曲名称: {type(error).__name__}")
                title = " ".join(song["name"].split())[:100]
                if title == "网易云音乐":
                    title = f"网易云单曲 {song['id']}"

                voice_sent, sent = await send_channels(
                    self._send_record(event, voice_url),
                    self._send_song_file(event, song, file_task, "lossless", title),
                )
                source = await file_task
                await self._record_delivery(
                    event, "分享", song, voice_sent, sent,
                    quality=source.quality if source else "",
                )
                if voice_sent or sent:
                    self._schedule_lyrics(event, {**song, "name": title})
                if not source:
                    await event.send(event.plain_result("未获取到完整音源，已跳过下载。"))
                elif not sent:
                    await event.send(event.plain_result("歌曲文件上传失败，请检查群文件权限和容量。"))
