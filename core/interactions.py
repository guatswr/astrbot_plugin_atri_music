import asyncio
import random
import re
import sqlite3

from astrbot.api.event import AstrMessageEvent
from astrbot.api import logger

from .music_api import DOWNLOAD_LEVELS
from .cloud import CLOUD
from .daily import DailyPlan


class MusicInteractions:
    async def _record_delivery(
        self, event: AstrMessageEvent | DailyPlan, kind: str, song: dict,
        voice: bool = False, file: bool = False, *, quality: str = "",
        reason: str = "", group_id: int | None = None,
    ) -> None:
        """Keep database failures independent of delivery and daily deduplication."""
        try:
            if not self.cfg.get("record_group_music", True):
                return
            if isinstance(event, DailyPlan):
                platform, chat, sender = event.platform_id, event.group_id, ""
            else:
                if group_id is None and (not event.get_group_id() or event.is_private_chat()):
                    return
                platform = event.get_platform_id()
                chat = group_id or event.get_group_id()
                sender = event.get_sender_id()
            await asyncio.to_thread(
                self.history.record, platform, chat, sender, kind, song, voice, file,
                quality if quality in DOWNLOAD_LEVELS else "", reason,
            )
        except Exception as error:
            logger.warning(f"音乐记录写入失败: {type(error).__name__}")

    async def _history_report(
        self, event: AstrMessageEvent, daily: bool = False, *, latest: bool = False,
        command: str = "", argument: str = "",
    ) -> str:
        if not event.get_group_id() or event.is_private_chat():
            return "请在目标群中查询。"
        if not self.cfg.get("record_group_music", True):
            return "群聊音乐记录已关闭。"
        try:
            scope = event.get_platform_id(), event.get_group_id()
            if command:
                viewer = event.get_sender_id()
                if not viewer:
                    return "无法识别当前成员。"
                personal = command == "听歌记录"
                value = str(argument).strip()
                limit = 999999 if personal else 365
                if not re.fullmatch(r"[1-9][0-9]{0,5}", value) or int(value) > limit:
                    hint = "正整数页码，最多 999999 页" if personal else "1 到 365 的天数"
                    return f"请在 /{command} 后填写{hint}。"
                return await asyncio.to_thread(
                    self.history.member_report, *scope, str(viewer), command, int(value),
                    allow_cloud=self._can_cloud(event),
                )
            if latest:
                return await asyncio.to_thread(self.history.last_delivery, *scope)
            return await asyncio.to_thread(self.history.report, *scope, daily)
        except Exception as error:
            logger.warning(f"音乐记录读取失败: {type(error).__name__}")
            return "音乐记录不可用，请检查插件数据目录。"

    @staticmethod
    def _interaction_scope(event: AstrMessageEvent) -> tuple[str, str, str] | None:
        if event.is_private_chat() or not event.get_group_id() or not event.get_sender_id():
            return None
        return str(event.get_platform_id()), str(event.get_group_id()), str(event.get_sender_id())

    async def _save_favorite(self, event: AstrMessageEvent, song: dict) -> str:
        scope = self._interaction_scope(event)
        if not scope:
            return "请在群聊中收藏歌曲。"
        if song.get("source") == CLOUD and not self._can_cloud(event):
            return "当前会话没有云盘访问权限。"
        try:
            added = await asyncio.to_thread(self.history.add_favorite, scope, song)
        except (sqlite3.Error, ValueError) as error:
            logger.warning(f"收藏写入失败: {type(error).__name__}")
            return "收藏失败，请稍后重试。"
        title = song["name"]
        return f"已收藏《{title}》。" if added else f"《{title}》已经在你的收藏里了。"

    async def _recommend(self, seed: dict) -> tuple[list[dict], str]:
        """Local library metadata stays local. Label same-artist fallbacks explicitly."""
        source = seed.get("source", "netease")
        if source not in ("netease", "library"):
            return [], ""
        local = source == "library"
        if not local and not self.music.configuration_error:
            songs = await self.music.similar_songs(seed["id"])
            if songs:
                return songs, "相似歌曲"
        artist = seed["artist"].split(" / ")[0].strip()
        if not artist or artist == "未知歌手":
            return [], ""
        if local:
            results = await asyncio.to_thread(self.library.search, artist, limit=11)
        elif not self.music.configuration_error:
            results = await self.music.search(artist, limit=11)
        else:
            return [], ""
        matches = []
        for song in results:
            names = (song.get("credits") or song["artist"]).split(" / ")
            if (str(song["id"]) != str(seed["id"])
                    and any(name.strip().casefold() == artist.casefold() for name in names)):
                matches.append(song)
        return matches[:10], "同歌手推荐"

    async def _interact(self, event: AstrMessageEvent, command: str) -> None:
        scope = self._interaction_scope(event)
        if not scope:
            event.stop_event()
            await event.send(event.plain_result("请在群聊中使用此功能。"))
            return
        argument = self._extract_keyword(event.message_str, ("/" + command, command))
        try:
            message = await self._run_interaction(event, scope, command, argument)
        except sqlite3.Error as error:
            logger.warning(f"音乐交互数据库异常: {type(error).__name__}")
            message = "音乐数据暂时不可用，请稍后重试。"
        if message:
            await event.send(event.plain_result(message))
        event.stop_event()

    async def _run_interaction(
        self, event: AstrMessageEvent, scope: tuple[str, str, str], command: str, arg: str,
    ) -> str | None:
        history_enabled = self.cfg.get("record_group_music", True)
        allow_cloud = self._can_cloud(event)
        if command == "收藏歌曲" and arg:
            return await self._begin_selection(event, arg, "favorite")
        if command == "取消收藏":
            if not re.fullmatch(r"[1-9][0-9]{0,17}", arg):
                return "请用 /取消收藏 编号，编号见 /我的收藏 中的 # 数字。"
            removed = await asyncio.to_thread(self.history.remove_favorite, scope, int(arg))
            if not removed:
                return "你的收藏里没有这个编号。"
            key = self._selection_key(event)
            pending = self._pending_selections.get(key)
            if pending and pending.operation == "favorites":
                self._clear_pending_selection(key)
                await self._recall_messages(event, pending.prompt_message_id)
            return "已取消收藏。用 /我的收藏 查看最新列表。"
        if command == "我的收藏":
            if arg and not re.fullmatch(r"[1-9][0-9]{0,5}", arg):
                return "请输入正整数页码，例如 /我的收藏 2。"
            page = int(arg or 1)
            rows = await asyncio.to_thread(self.history.favorites, scope, page, allow_cloud=allow_cloud)
            if not rows:
                return "本页暂无收藏。可用 /收藏歌曲 歌名 添加。"
            lines = [f"你在本群的收藏 · 第 {page} 页"]
            for index, song in enumerate(rows[:10], 1):
                prefix = "[云盘] " if song.get("source") == CLOUD else ""
                lines.append(f"{index}. {prefix}{song['name']} — {song['artist']}  #{song['favorite_id']}")
            lines.append("回复左侧序号播放，移除请发送 /取消收藏 右侧编号（不含 #）。")
            if len(rows) > 10:
                lines.append(f"下一页 /我的收藏 {page + 1}")
            await self._show_choices(event, rows[:10], "\n".join(lines), "favorites")
            return None

        if command == "随机点歌":
            if arg == "收藏":
                rows = await asyncio.to_thread(self.history.favorites, scope, shuffle=True, allow_cloud=allow_cloud)
                if not rows:
                    return "你在本群还没有收藏。"
                song = rows[0]
            elif arg:
                songs = await self._find_songs(arg, "play", event)
                if not songs:
                    return "没有找到匹配的歌曲，请换个关键词。"
                song = random.choice(songs)
            else:
                song = None
                if history_enabled:
                    song = await asyncio.to_thread(self.history.requested_song, scope, shuffle=True, allow_cloud=allow_cloud)
                    if song and song.get("source") == "library":
                        song = await asyncio.to_thread(self.library.get_song, song["id"])
                        if song and not song["path"]:
                            song = None
                if not song:
                    song = await asyncio.to_thread(self.library.random_song)
                if not song:
                    return "暂无可随机播放的歌曲，试试 /随机点歌 歌手名 或 /随机点歌 收藏。"
        else:
            if arg:
                return f"/{command} 使用你在本群最近成功点播的歌曲，无需参数。"
            if not history_enabled:
                return "群聊音乐记录已关闭，无法读取上一首。"
            song = await asyncio.to_thread(self.history.requested_song, scope, allow_cloud=allow_cloud)
            if not song:
                return "还没有你在本群的成功点歌记录，请先用 /点歌 歌名。"
            if command == "收藏歌曲":
                return await self._save_favorite(event, song)
            if command == "相似歌曲":
                songs, label = await self._recommend(song)
                if not songs:
                    return "暂时没有找到相似歌曲或同歌手的其他作品。"
                text = self.music.format_search_result(songs)
                await self._show_choices(
                    event, songs, f"《{song['name']}》· {label}\n{text}", "similar"
                )
                return None
        previous = self._clear_pending_selection(self._selection_key(event))
        if previous:
            await self._recall_messages(event, previous.prompt_message_id)
        await self._send_song(event, song)
        return None
