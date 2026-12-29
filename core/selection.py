import asyncio
import random
import re
from typing import Any

from astrbot.api.event import AstrMessageEvent
from astrbot.api import logger

from .cloud import cloud_allowed
from .state import PendingSelection


class SelectionWorkflow:
    @staticmethod
    def _extract_keyword(
        message: str,
        prefixes: tuple[str, ...] = ("/点歌", "点歌"),
    ) -> str:
        text = message.strip()
        for prefix in prefixes:
            if text.startswith(prefix):
                return text[len(prefix):].strip()
        return text

    @staticmethod
    def _selection_key(event: AstrMessageEvent) -> str:
        """Build a stable, per-user chat key independent of unique_session."""
        platform_id = event.get_platform_id()
        sender_id = event.get_sender_id()
        group_id = event.get_group_id()
        chat_id = f"group:{group_id}" if group_id else f"private:{sender_id}"
        return f"{platform_id}:{chat_id}:user:{sender_id}"

    def _clear_pending_selection(self, key: str) -> PendingSelection | None:
        pending = self._pending_selections.pop(key, None)
        timeout_task = self._selection_timeouts.pop(key, None)
        if timeout_task and timeout_task is not asyncio.current_task():
            timeout_task.cancel()
        return pending

    async def _expire_selection(self, key: str, event: AstrMessageEvent) -> None:
        try:
            await asyncio.sleep(60)
            if key not in self._pending_selections:
                return
            pending = self._clear_pending_selection(key)
            if pending and pending.prompt_message_id is not None:
                await self._recall_messages(event, pending.prompt_message_id)
            command = {
                "broadcast": "/点歌群发 歌名", "favorite": "/收藏歌曲 歌名",
                "favorites": "/我的收藏", "similar": "/相似歌曲", "library": "/曲库列表",
                "cloud": "/点歌 云盘",
            }.get(pending.operation if pending else "", "/点歌 歌名")
            await event.send(
                event.plain_result(f"选择时间到啦，请重新告诉亚托莉：{command}")
            )
        except asyncio.CancelledError:
            pass
        except Exception as e:
            logger.warning(f"发送点歌超时提示失败: {e}")

    async def _set_pending_selection(
        self,
        event: AstrMessageEvent,
        songs: list[dict],
        prompt_message_id: Any = None,
        operation: str = "play",
        query: str = "",
    ) -> None:
        key = self._selection_key(event)
        previous = self._clear_pending_selection(key)
        if previous and previous.prompt_message_id is not None:
            await self._recall_messages(event, previous.prompt_message_id)
        self._pending_selections[key] = PendingSelection(
            songs=songs,
            prompt_message_id=prompt_message_id,
            operation=operation,
            query=query.strip(),
        )
        self._selection_timeouts[key] = asyncio.create_task(
            self._expire_selection(key, event)
        )

    def _can_cloud(self, event: AstrMessageEvent) -> bool:
        return (cloud_allowed(getattr(self, "cfg", {}), event)
                and bool(self.music.cookie) and not self.music.configuration_error)

    async def _cloud_command(self, event: AstrMessageEvent, arg: str) -> str | None:
        if not cloud_allowed(getattr(self, "cfg", {}), event):
            return "云盘未开启或当前会话没有访问权限。"
        if arg == "同步" and getattr(event, "is_admin", lambda: False)() is not True:
            return "仅 AstrBot 管理员可手动同步云盘。"
        if not await self.cloud.ready(force=arg == "同步"):
            return self.cloud.error or "云盘正在同步，请稍后重试。"
        if arg in ("状态", "同步"):
            label = "同步完成" if arg == "同步" else "云盘索引"
            return f"{label} · {len(self.cloud.tracks)} 首{self.cloud.capacity}"
        if not self.cloud.tracks:
            return "当前云盘没有可用歌曲。"
        if arg == "随机":
            song = random.choice(list(self.cloud.tracks.values())).copy()
            previous = self._clear_pending_selection(self._selection_key(event))
            await self._send_song(event, song, (previous.prompt_message_id,) if previous else ())
            return None
        query = ""
        if not arg or arg == "列表" or arg.startswith("列表 "):
            value = arg.removeprefix("列表").strip() or "1"
            if not re.fullmatch(r"[1-9][0-9]{0,5}", value):
                return "请输入正整数页码，例如 /点歌 云盘 列表 2。"
            page = int(value)
            count = len(self.cloud.tracks)
            start = (page - 1) * 10
            songs = [item.copy() for item in list(self.cloud.tracks.values())[start:start + 10]]
            if not songs:
                return "本页暂无云盘歌曲。"
            text = f"云盘 · 第 {page}/{(count + 9) // 10} 页\n"
            text += self.music.format_search_result(songs)
            if start + 10 < count:
                text += f"\n下一页 /点歌 云盘 列表 {page + 1}"
        else:
            songs = await self.cloud.search(arg)
            if not songs:
                return "云盘中没有匹配的歌曲。"
            text = self.music.format_search_result(songs)
            query = arg
        await self._show_choices(event, songs, text, "cloud", query=query)

    async def _find_songs(
        self, keyword: str, operation: str, event: AstrMessageEvent | None = None,
    ) -> list[dict]:
        cloud = self.cloud if event is not None and self._can_cloud(event) else None
        return await self.sources.search(self.library, self.music, keyword, operation, cloud=cloud)

    async def _begin_selection(
        self,
        event: AstrMessageEvent,
        keyword: str,
        operation: str,
    ) -> str | None:
        songs = await self._find_songs(keyword, operation, event)
        if not songs:
            if self.music.configuration_error:
                return (
                    "本地曲库中没有找到这首歌，而且网易云服务配置无效："
                    f"{self.music.configuration_error}"
                )
            return f"亚托莉没有找到与「{keyword}」相关的歌曲……"

        search_result = self.music.format_search_result(songs, operation=operation)
        await self._show_choices(
            event, songs, search_result, operation,
            query=keyword if operation == "play" else "",
        )

    async def _show_choices(
        self, event: AstrMessageEvent, songs: list[dict], text: str, operation: str,
        *, query: str = "",
    ) -> None:
        prompt_message_id = await self._send_trackable_text(event, text)
        kwargs = {"query": query} if query else {}
        await self._set_pending_selection(
            event,
            songs,
            prompt_message_id,
            operation=operation,
            **kwargs,
        )
        event.stop_event()

    async def _handle_selection(self, event: AstrMessageEvent):
        key = self._selection_key(event)
        pending = self._pending_selections.get(key)
        if not pending:
            return

        idx = int(event.message_str.strip()) - 1
        if idx < 0 or idx >= len(pending.songs):
            await event.send(
                event.plain_result(
                    f"这个序号不对哦，请回复 1 到 {len(pending.songs)} 之间的数字"
                )
            )
            event.stop_event()
            return

        pending = self._clear_pending_selection(key)
        if not pending:
            return
        event.stop_event()
        cleanup_message_ids = (
            pending.prompt_message_id,
            self._event_message_id(event),
        )
        if pending.operation == "favorite":
            await self._recall_messages(event, *cleanup_message_ids)
            message = await self._save_favorite(event, pending.songs[idx])
            await event.send(event.plain_result(message))
        elif pending.operation == "broadcast":
            logger.info(f"收到群发序号 {idx + 1}，进入群聊勾选")
            await self._start_broadcast_group_selection(
                event,
                pending.songs[idx],
                cleanup_message_ids=cleanup_message_ids,
            )
        else:
            logger.info(f"收到选歌序号 {idx + 1}，开始发送歌曲")
            selected_song = pending.songs[idx]
            if pending.query:
                selected_song = {**selected_song, "query": pending.query}
            if selected_song.get("source") == "library":
                self._start_background_task(
                    self._send_song(
                        event,
                        selected_song,
                        cleanup_message_ids=cleanup_message_ids,
                    ),
                    f"发送曲库歌曲《{selected_song['name']}》",
                )
            else:
                await self._send_song(
                    event,
                    selected_song,
                    cleanup_message_ids=cleanup_message_ids,
                )
